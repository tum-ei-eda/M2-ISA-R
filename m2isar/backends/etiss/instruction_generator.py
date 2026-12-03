# SPDX-License-Identifier: Apache-2.0
#
# This file is part of the M2-ISA-R project: https://github.com/tum-ei-eda/M2-ISA-R
#
# Copyright (C) 2022
# Chair of Electrical Design Automation
# Technical University of Munich

"""Functions for generating function and instruction behavior."""

import logging

from mako.template import Template

from ...metamodel import arch, behav, type_info, attribute_info
from ... import M2UnsupportedError
from . import BlockEndType, instruction_utils
from .instruction_transform import InstructionTransformVisitor
from .instruction_utils import actual_size
from .templates import template_dir

logger = logging.getLogger("instruction_generator")

def generate_arg_str(arg: arch.FnParam):
	arg_name = f" {arg.name}" if arg.name is not None else ""
	if isinstance(arg.ty, type_info.PrimitiveType):
		arg_type = instruction_utils.data_type_map[arg.ty.kind]
		arg_size = actual_size(arg.ty.size)
		full_type = f"{arg_type}{arg_size}"
	else:
		if not (isinstance(arg.ty, type_info.PointerType) and isinstance(arg.ty.ty, type_info.PrimitiveType)):
			raise M2UnsupportedError(f"ETISS does not support parameter {arg.name} of type {arg.ty}")
		if arg.ty.ty.kind == type_info.TypeKind.VOID:
			full_type = "void*"
		else:
			arg_type = instruction_utils.data_type_map[arg.ty.ty.kind]
			arg_size = actual_size(arg.ty.ty.size)
			full_type = f"{arg_type}{arg_size}*"

	return f'{full_type}{arg_name}'

def generate_functions(core: arch.CoreDef, static_scalars: bool, decls_only: bool, generate_coverage: bool):
	"""Return a generator object to generate function behavior code. Uses function
	definitions in the core object.
	"""

	# load the instruction_transform generators
	visitor = InstructionTransformVisitor()

	fn_template = Template(filename=str(template_dir/'etiss_function.mako'))

	core_default_width = core.parameters['XLEN'].value
	core_name = core.name

	for fn_name, fn_def in core.functions.items():
		logger.debug("setting up function generator for %s", fn_name)

		if fn_def.extern and not decls_only:
			continue

		return_type = instruction_utils.data_type_map[fn_def.ty.kind]
		if fn_def.ty.size:
			return_type += f'{actual_size(fn_def.ty.size)}'

		# set up a transformer context and generate code
		context = instruction_utils.TransformerContext(core.parameters, core.memories, core.memory_aliases, core.register_banks,
												 core.register_aliases, fn_def.args, fn_def.attributes, core.functions,
												 0, core_default_width, core_name, static_scalars, core.intrinsics, generate_coverage, True)

		logger.debug("generating code for %s", fn_name)

		out_code = instruction_utils.CodePartsContainer()

		if not decls_only:
			fn_def.operation.line_info = fn_def.function_info
			out_code = visitor.generate(fn_def.operation, context)
			out_code.format(ARCH_NAME=core_name)

		#fn_def.static = not context.used_arch_data

		logger.debug("generating header for %s", fn_name)

		args_list = [generate_arg_str(arg) for arg in fn_def.args.values()]

		# if function needs access to ETISS architecture data, add these as arguments to the function
		if attribute_info.FunctionAttribute.ETISS_NEEDS_ARCH in fn_def.attributes or (not fn_def.extern and not fn_def.static):
			args_list = ['ETISS_CPU * const cpu', 'ETISS_System * const system', 'void * const * const plugin_pointers'] + args_list

		fn_args = ', '.join(args_list)

		logger.debug("rendering template for %s", fn_name)

		templ_str = fn_template.render(
			return_type=return_type,
			fn_name=fn_name,
			args_list=fn_args,
			static=fn_def.static,
			extern=fn_def.extern,
			operation=out_code.initial_required
		)

		yield (fn_name, templ_str)

def generate_fields(core_default_width, instr_def: arch.Instruction):
	"""Generate the extraction code for all fields of an instr_def"""

	enc_idx = 0

	seen_fields = {}

	fields_code = ""
	asm_printer_code = []

	logger.debug("generating instruction parameters for %s", instr_def.name)

	def field_kind(name):
		operand = instr_def.operands.get(name)
		if operand is not None:
			return type_info.TypeKind.INT if operand.signed else type_info.TypeKind.UINT
		return instr_def.fields[name].ty.kind

	# iterate from LSB to MSB
	for enc in reversed(instr_def.encoding):
		if isinstance(enc, arch.BitField):
			# parameter field
			logger.debug("adding parameter %s", enc.name)

			if enc.name not in seen_fields:
				# first encounter of this parameter, instantiate a new integer for it
				seen_fields[enc.name] = 255
				width = actual_size(instr_def.fields[enc.name].ty.size)
				fields_code += f'{instruction_utils.data_type_map[field_kind(enc.name)]}{width} {enc.name} = 0;\n'

			lower = enc.range.lower
			length = enc.range.length

			if seen_fields[enc.name] > lower:
				seen_fields[enc.name] = lower

			# generate extraction code
			fields_code += f'static BitArrayRange R_{enc.name}_{lower}({enc_idx+length-1}, {enc_idx});\n'
			fields_code += f'{enc.name} += R_{enc.name}_{lower}.read(ba) << {lower};\n'

			# keep track of current position in encoding
			enc_idx += length
		else:
			# fixed encoding bits
			logger.debug("adding fixed encoding part")
			enc_idx += enc.length

	logger.debug("generating asm_printer and sign extensions")
	for field_name, field_descr in reversed(instr_def.fields.items()):
		# generate asm_printer code
		asm_printer_code.append(f'{field_name}=" + std::to_string({field_name}) + "')

		# generate sign extension if necessary
		if field_kind(field_name) == type_info.TypeKind.INT and field_descr.ty.size < core_default_width:
			fields_code += '\n'
			fields_code += f'struct {{etiss_int{core_default_width} x:{field_descr.ty.size};}} {field_name}_ext;\n'
			fields_code += f'{field_name} = {field_name}_ext.x = {field_name};'

	asm_printer_code = f'ss << "{instr_def.name.lower()}" << " # " << ba << (" [' + ' | '.join(reversed(asm_printer_code)) + ']");'

	return (fields_code, asm_printer_code, seen_fields, enc_idx)

def generate_instruction_callback(core: arch.CoreDef, instr_def: arch.Instruction, fields, static_scalars: bool, block_end_on: BlockEndType, generate_coverage: bool):
	visitor = InstructionTransformVisitor()

	instr_name = instr_def.name
	core_name = core.name
	misc_code = []
	core_default_width = core.parameters['XLEN'].value
	fields_code, _, _, enc_idx = fields

	callback_template = Template(filename=str(template_dir/'etiss_instruction_callback.mako'))

	context = instruction_utils.TransformerContext(core.parameters, core.memories, core.memory_aliases, core.register_banks, core.register_aliases, instr_def.fields, instr_def.attributes,
							core.functions, enc_idx, core_default_width, core_name, static_scalars, core.intrinsics, generate_coverage, False)

	# force a block end if necessary
	if ((attribute_info.InstrAttribute.NO_CONT in instr_def.attributes
	  			and attribute_info.InstrAttribute.COND not in instr_def.attributes
				and block_end_on == BlockEndType.UNCOND)
			or (
				attribute_info.InstrAttribute.NO_CONT in instr_def.attributes
				and block_end_on == BlockEndType.ALL)
			):

		logger.debug("adding forced block end")
		misc_code.append('ic.force_block_end_ = true;')

	# generate instruction behavior code
	logger.debug("generating behavior code for %s", instr_def.name)

	instr_def.operation.line_info = instr_def.function_info
	out_code = visitor.generate(instr_def.operation, context)
	out_code.format(ARCH_NAME=core_name)

	logger.debug("rendering template for %s", instr_def.name)

	callback_str = callback_template.render(
		instr_name=instr_name,
		misc_code=misc_code,
		fields_code=fields_code,
		operation=out_code,
		reg_dependencies=[],	#context.dependent_regs,
		reg_affected=[],		#context.affected_regs,
		core_default_width=core_default_width,
	)

	return callback_str

def generate_instructions(core: arch.CoreDef, static_scalars: bool, block_end_on: BlockEndType, generate_coverage: bool):
	"""Return a generator object to generate instruction behavior code. Uses instruction
	definitions in the core object.
	"""

	instr_template = Template(filename=str(template_dir/'etiss_instruction.mako'))

	error_fn = None
	for fn in core.functions.values():
		if attribute_info.FunctionAttribute.ETISS_TRAP_TRANSLATE_FN in fn.attributes:
			error_fn = fn
			break

	core_name = core.name
	seen_instr_names = set()

	for (code, mask), instr_def in core.instructions.items():
		logger.debug("setting up instruction generator for %s", instr_def.name)

		instr_name = instr_def.name
		instr_name2 = instr_name
		if instr_name2 in seen_instr_names:
			def gen_rand_suffix(length: int = 8):
				# TODO: fixed seed?
				import uuid
				return str(uuid.uuid4()).replace('-', '')[:length]
			logger.info("Found duplicate instr name: %s", instr_name2)
			suffix = gen_rand_suffix(8)
			instr_name2_new = f"{instr_name2}_{suffix}"
			logger.info(f"Changing to %s...", instr_name2_new)
			instr_name2 = instr_name2_new
		seen_instr_names.add(instr_name)

		if instr_def.attributes is None:
			instr_def.attributes = []

		# generate instruction parameter extraction code
		fields = generate_fields(core.parameters['XLEN'].value, instr_def)
		fields_code, asm_printer_code, seen_fields, enc_idx = fields

		code_string = f'{code:#0{int(enc_idx/4)}x}'
		mask_string = f'{mask:#0{int(enc_idx/4)}x}'

		if attribute_info.InstrAttribute.ENABLE in instr_def.attributes:
			cond = instr_def.attributes[attribute_info.InstrAttribute.ENABLE]
			new_op = behav.Operation([
				behav.Conditional(
					[cond[0]],
					[
						instr_def.operation.statements,
						behav.ProcedureCall(error_fn, [behav.Literal(-11)])
					]
				)
			])
			instr_def.operation = new_op
			instr_def.throws = True

		callback_str = generate_instruction_callback(core, instr_def, fields, static_scalars, block_end_on, generate_coverage)

		# render code for whole instruction
		templ_str = instr_template.render(
			instr_name=instr_name,
			instr_name2=instr_name2,
			seen_fields=seen_fields,
			enc_idx=enc_idx,
			core_name=core_name,
			code_string=code_string,
			mask_string=mask_string,
			fields_code=fields_code,
			asm_printer_code=asm_printer_code,
			callback_code=callback_str
		)

		yield (instr_name, (code, mask), instr_def.ext_name, templ_str)
