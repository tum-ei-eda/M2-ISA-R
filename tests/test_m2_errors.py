"""Invalid input, models and arguments raise M2 errors, not AssertionError."""
import pickle
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from m2isar import M2Error, M2NameError, M2TypeError, M2UnsupportedError, M2ValueError
from m2isar.backends.etiss import writer as etiss_writer
from m2isar.backends.spike.plugin import Unsupported
from m2isar.diagnostics import M2ValidationError, M2WarningError
from m2isar.backends.disass.asm_formatter import AsmFormatter
from m2isar.backends.etiss.virtualstruct_utils import process_gdb_xml_descr_args
from m2isar.frontends.coredsl2.parser import main as parse
from m2isar.metamodel import arch, dump_model, load_model, type_info


class M2ErrorTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def parse(self, source):
        path = self.directory / 'test.core_desc'
        path.write_text(source)
        parse([str(path)])

    def assert_parse_fails(self, source, message):
        """The frontend logs ``message`` as critical and exits."""
        with self.assertLogs('parser', 'CRITICAL') as logs, self.assertRaises(SystemExit):
            self.parse(source)
        self.assertIn(message, '\n'.join(logs.output))

    def assert_cli_fails(self, module, source, message):
        path = self.directory / 'test.core_desc'
        path.write_text(source)
        result = subprocess.run(
            [sys.executable, '-m', module, str(path)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_missing_import(self):
        for module in ('m2isar.frontends.coredsl2.parser', 'm2isar.frontends.coredsl2_set.parser'):
            with self.subTest(module=module):
                self.assert_cli_fails(
                    module, 'import "missing.core_desc"\nCore C { }',
                    'missing.core_desc not found',
                )

    def test_enable_takes_one_expression(self):
        source = ('InstructionSet S { instructions { I [[enable(1, 2)]] '
                  '{ encoding: 32\'b0; behavior: {} } } }\nCore C provides S { }')
        for module in ('m2isar.frontends.coredsl2.parser', 'm2isar.frontends.coredsl2_set.parser'):
            with self.subTest(module=module):
                self.assert_cli_fails(
                    module, source,
                    '[[enable]] of instruction I takes one expression',
                )

    def test_duplicate_unencoded_instruction(self):
        sources = {
            'm2isar.frontends.coredsl2.parser':
                'Core C { instructions { I { encoding: auto; behavior: {} } '
                'I { encoding: auto; behavior: {} } } }',
            'm2isar.frontends.coredsl2_set.parser':
                'InstructionSet S { instructions { I { encoding: auto; behavior: {} } '
                'I { encoding: auto; behavior: {} } } }',
        }
        for module, source in sources.items():
            with self.subTest(module=module):
                self.assert_cli_fails(
                    module, source,
                    'Instruction I without encoding is defined twice',
                )

    def test_conflicting_register_file_attributes(self):
        self.assert_parse_fails(
            'Core C { architectural_state { register unsigned<32> X[32] [[is_main_reg]] [[is_float_reg]]; } }',
            'Register X can only be one of the main, float and vector register files')

    def test_string_literal_in_behavior(self):
        self.assert_parse_fails(
            'Core C { architectural_state { register unsigned<32> X[32] [[is_main_reg]]; }\n'
            'instructions { I { encoding: 32\'b0; behavior: { X[0] = "abc"; } } } }',
            "Unsupported literal 'abc' of type STR<3> in behavior @ ")

    def test_model_files(self):
        path = self.directory / 'other.m2isarmodel'
        path.write_bytes(pickle.dumps({}))
        with self.assertRaisesRegex(M2TypeError, 'does not hold an M2Model'):
            load_model(path)
        with self.assertRaisesRegex(M2ValueError, 'Invalid suffix .txt'):
            dump_model(None, self.directory / 'model.txt')

    def test_metamodel_constructors(self):
        with self.assertRaises(M2TypeError):
            type_info.FixedType(type_info.TypeKind.INT, 8, 1)
        with self.assertRaises(M2TypeError):
            arch.Memory('M', type_info.PrimitiveType(type_info.TypeKind.VOID, 0), 4, {})
        with self.assertRaises(M2TypeError):
            arch.FnParam('p', type_info.ArrayType(type_info.PrimitiveType(type_info.TypeKind.UINT, 8), 4))

    def test_assembly_format_functions(self):
        self.assertEqual(AsmFormatter().format('{name(rd)}, {imm}', rd=1, imm=4), 'ra, 4')
        with self.assertRaisesRegex(M2TypeError, 'takes one argument'):
            AsmFormatter().format('{name(rd, rd)}', rd=1)
        with self.assertRaisesRegex(M2NameError, 'Unknown function foo'):
            AsmFormatter().format('{foo(rd)}', rd=1)
        with self.assertRaisesRegex(M2NameError, r'Unknown function name\(rd\)\(\)'):
            AsmFormatter().format('{name(rd)(rd)}', rd=1)

    def test_gdb_mapping_arguments(self):
        with self.assertRaisesRegex(M2ValueError, 'expected core:path'):
            process_gdb_xml_descr_args(['no_colon'], ['C'])
        with self.assertRaisesRegex(M2NameError, 'Unknown core D'):
            process_gdb_xml_descr_args(['D:regs.xml'], ['C'])

    def test_unsupported_error(self):
        self.assertTrue(issubclass(M2UnsupportedError, NotImplementedError))
        self.assertTrue(issubclass(M2UnsupportedError, M2Error))
        self.assertTrue(issubclass(Unsupported, M2UnsupportedError))

    def test_multidimensional_register_is_unsupported(self):
        self.assert_parse_fails(
            'Core C { architectural_state { register unsigned<32> X[32] [[is_main_reg]]; register unsigned<8> R[2][2]; } }',
            'arrays with more than one dimension are not supported')

    def test_etiss_rejects_fixed_point(self):
        self.parse('Core C { architectural_state { register unsigned<32> X[32] [[is_main_reg]]; register fixed<8, 1> Q; } }')
        model = self.directory / 'gen_model' / 'test.m2isarmodel'
        with mock.patch('sys.argv', ['etiss_writer', str(model)]), \
                self.assertRaisesRegex(M2UnsupportedError, 'does not support fixed-point types.*register Q'):
            etiss_writer.setup()

    def test_line_info(self):
        line_info = SimpleNamespace(file_path='a.core_desc', start_line_no=3)
        error = M2ValueError('bad value', line_info=line_info)
        self.assertIs(error.line_info, line_info)
        self.assertEqual(str(error), 'bad value @ a.core_desc:3')
        self.assertEqual(error.args, ('bad value',))
        self.assertEqual(str(M2NameError('unknown')), 'unknown')
        self.assertIsNone(M2TypeError('no location').line_info)
        self.assertEqual(str(M2ValidationError('bad', 'InvalidOperationType', line_info)),
                         'bad [com.minres.coredsl.InvalidOperationType] @ a.core_desc:3')
        warning = M2WarningError('shift [-Wshift-overflow]', 'shift-overflow', line_info)
        self.assertEqual(str(warning), 'shift [-Wshift-overflow] @ a.core_desc:3')
        self.assertIsInstance(warning, RuntimeError)


if __name__ == '__main__':
    unittest.main()
