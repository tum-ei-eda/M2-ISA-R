# SPDX-License-Identifier: Apache-2.0
#
# This file is part of the M2-ISA-R project: https://github.com/tum-ei-eda/M2-ISA-R
#
# Copyright (C) 2022
# Chair of Electrical Design Automation
# Technical University of Munich

"""Utility classes and functions for instruction generation."""

from dataclasses import asdict, dataclass
from itertools import chain
from string import Template

from ... import M2TypeError, M2UnsupportedError, M2ValueError
from ...metamodel import arch, type_info, attribute_info
from ...metamodel.code_info import LineInfo
from . import replacements

data_type_map = {
	type_info.TypeKind.INT: 'etiss_int',
	type_info.TypeKind.UINT: 'etiss_uint',
	type_info.TypeKind.VOID: 'void'
}


MEM_VAL_REPL = 'mem_val_'
FN_VAL_REPL = "fn_val_"

def actual_size(size, min_=8, max_=128):
	"""Calculate a fitting c datatype width for any arbitrary size."""

	s = 1 << (arch.get_const_or_val(size) - 1).bit_length()
	if s > max_:
		raise M2ValueError("value too big")

	return s if s >= min_ else min_

def initializer_literal(value, ty):
	"""Format an integer reset value without exceeding C++ literal widths."""
	unsigned = ty.kind == type_info.TypeKind.UINT
	if -(1 << 63) < value <= ((1 << 64) - 1 if unsigned else (1 << 63) - 1):
		return f'{value}{"ULL" if unsigned else "LL"}'
	if not -(1 << 127) <= value < (1 << 128):
		raise M2TypeError("Initializer value exceeds 128 bits")
	bits = value & ((1 << 128) - 1)
	expression = f'(((etiss_uint128){bits >> 64}ULL << 64) | {bits & ((1 << 64) - 1)}ULL)'
	return expression if unsigned else f'((etiss_int128){expression})'


def reg_type_info(reg) -> str:
    if isinstance(reg.ty, type_info.ArrayType):
        ty = reg.ty.element_type
    elif isinstance(reg.ty, type_info.PrimitiveType):
        ty = reg.ty
    elif isinstance(reg.ty, type_info.PointerType):
        return reg_type_info(reg.ty)
    else:
        raise M2UnsupportedError("Register type must be ArrayType or PrimitiveType")

    if ty.kind not in (type_info.TypeKind.UINT, type_info.TypeKind.INT):
        raise M2UnsupportedError(f"ETISS supports only integer registers, not {ty}")

    return data_type_map[ty.kind]


class CodeString:
	"""Code string object. Tracks generate C++ code and various metadata for recursive
	code generation.
	"""

	mem_ids: "list[MemID]"
	function_calls: "list[FnID]"
	line_infos: "list[LineInfo]"

	def __init__(self, code, static, size, signed, regs_affected=None, line_infos=[]):
		self.code = code
		self.static = attribute_info.AccessAttribute(static)
		self.size = size
		self.signed = signed
		self.mem_ids = []
		self.memory_target = None
		self.regs_affected = regs_affected if isinstance(regs_affected, set) else set()
		self.is_literal = False
		self.function_calls = []
		self.check_trap = False

		if isinstance(line_infos, LineInfo):
			self.line_infos = [line_infos]
		elif isinstance(line_infos, list):
			self.line_infos = line_infos
		else:
			self.line_infos = []


	@property
	def needs_fn_call(self):
		return len(self.function_calls) > 0

	@property
	def is_mem_access(self):
		return len(self.mem_ids) > 0

	@property
	def write_mem_ids(self):
		for m in self.mem_ids:
			if m.write:
				yield m

	@property
	def read_mem_ids(self):
		for m in self.mem_ids:
			if not m.write or getattr(m, "read_before_write", False):
				yield m

	def __str__(self):
		return self.code

	def __format__(self, format_spec):
		return self.code

@dataclass
class MemID:
	"""Track a memory access across recursive code generation."""
	mem_space: arch.Memory
	mem_id: int
	index: CodeString
	access_size: int
	write: bool = None
	read_before_write: bool = False

@dataclass
class ExpressionEvaluation:
	"""Ordered statements that compute a value at its expression evaluation point."""
	sequence: "list[CodeString]"
	write: bool = False

@dataclass
class FnID:
	"""Track a required function call across recursive code generation."""
	fn_call: arch.Function
	fn_id: int
	args: CodeString

@dataclass
class CodePartsContainer:
	"""Container class to encapsulate different ETISS JIT code snippet types."""
	pre_initial_debug_returning: str = None
	initial_required: str = None
	optional_middle: str = None
	appended_required: str = None
	appended_optional: str = None
	appended_returning_required: str = None

	def generate(self):
		return {name.replace("_", "").upper(): part for name, part in asdict(self).items() if part is not None}

	def format(self, mapping={}, **kwargs):
		for name in asdict(self):
			part = getattr(self, name)
			if not part:
				continue

			formatted = Template(part).safe_substitute(mapping, **kwargs)
			setattr(self, name, formatted)


class TransformerContext:
	"""Track miscellaneous information throughout the code generation process. Also
	provides helper functions for staticness conversion etc.
	"""

	def __init__(self, parameters: "dict[str, arch.Parameter]", memories: "dict[str, arch.Memory]", memory_aliases: "dict[str, arch.Alias]",
			registers: "dict[str, arch.Memory]", register_aliases: "dict[str, arch.Memory]", fields: "dict[str, arch.BitFieldDescr]",
			attributes: "list[attribute_info.InstrAttribute]", functions: "dict[str, arch.Function]", instr_size: int, native_size: int,
			arch_name: str, static_scalars: bool, intrinsics, generate_coverage: bool, ignore_static: bool = False):

		self.parameters = parameters
		self.memories = memories
		self.memory_aliases = memory_aliases
		self.registers = registers
		self.register_aliases = register_aliases
		self.fields = fields
		self.attributes = attributes if attributes else []
		self.functions = functions
		self.instr_size = instr_size
		self.native_size = native_size
		self.arch_name = arch_name
		self.intrinsics = intrinsics
		self.static_scalars = static_scalars
		self.generate_coverage = generate_coverage

		self.ignore_static = ignore_static

		self.found_code_infos = []

		self.code_lines = []

		self.pc_reg = None
		self.pc_mem = None

		for _, reg_descr in chain(self.registers.items(), self.register_aliases.items()):
			if attribute_info.RegisterAttribute.IS_PC in reg_descr.attributes:
				self.pc_mem = reg_descr
				break

		self.raise_fn: arch.Function = None
		self.mem_raise_fn: arch.Function = None

		for fn_name, fn_def in self.functions.items():
			if attribute_info.FunctionAttribute.ETISS_TRAP_ENTRY_FN in fn_def.attributes:
				self.raise_fn = fn_def
			if attribute_info.FunctionAttribute.ETISS_TRAP_TRANSLATE_FN in fn_def.attributes:
				self.mem_raise_fn = fn_def

		self.generates_exception = False
		self.is_exception = False
		self.temp_var_count = 0
		self.mem_var_count = 0
		self.fn_var_count = 0
		self.affected_regs = set()
		self.dependent_regs = set()
		self.used_arch_data = False

	def make_static(self, val, signed=False):
		"""Wrap a static expression."""

		sign = {False: "U", True: ""}

		if self.ignore_static:
			return val

		return Template(f'" + std::to_string({val}) + "{sign[signed]}LL').safe_substitute(**replacements.rename_static)

	def wrap_codestring(self, val, static=False):
		"""Wrap an entire static line."""

		if self.ignore_static or static:
			return val

		return f'cp.code() += "{val}\\n";'

	def get_constant_or_val(self, name_or_val):
		"""Convenience accessor for constant values."""
		if isinstance(name_or_val, int):
			return name_or_val

		return self.parameters[name_or_val]
