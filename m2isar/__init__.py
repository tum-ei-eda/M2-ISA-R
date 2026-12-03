# SPDX-License-Identifier: Apache-2.0
#
# This file is part of the M2-ISA-R project: https://github.com/tum-ei-eda/M2-ISA-R
#
# Copyright (C) 2022
# Chair of Electrical Design Automation
# Technical University of Munich

"""This is the top-level M2-ISA-R package. The project is divided into three major parts:

* :mod:`m2isar.metamodel`, the metamodel classes and helpers.
* :mod:`m2isar.backends`, consumers of M2-ISA-R models. Provided are an architecture plugin
  generator for ETISS and a graphical tool to inspect M2-ISA-R models.
* :mod:`m2isar.frontends`, producers of M2-ISA-R models. Currently provided is a parser for
  CoreDSL 2 ISA models.
"""

__version__ = "0.1.7"

from collections.abc import Iterable

class M2Error(Exception):
	"""Base class of M2-ISA-R's errors.

	``line_info`` optionally locates the error in the CoreDSL source; the message
	then ends with `` @ file:line``.
	"""

	def __init__(self, *args, line_info=None):
		super().__init__(*args)
		self.line_info = line_info

	def __str__(self):
		text = super().__str__()
		if getattr(self.line_info, 'file_path', None) is None:
			return text
		return f'{text} @ {self.line_info.file_path}:{self.line_info.start_line_no}'

class M2ValueError(M2Error, ValueError):
	pass

class M2NameError(M2Error, NameError):
	pass

class M2DuplicateError(M2NameError):
	pass

class M2TypeError(M2Error, TypeError):
	pass

class M2SyntaxError(M2Error, SyntaxError):
	pass

class M2UnsupportedError(M2Error, NotImplementedError):
	"""Valid input that this frontend, transform or backend cannot handle (yet)."""

def flatten(xs):
	for x in xs:
		if isinstance(x, Iterable) and not isinstance(x, (str, bytes)):
			yield from flatten(x)
		else:
			yield x
