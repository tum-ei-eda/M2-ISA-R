"""Binary fixed-point types: ``fixed<W, I>``, decimal literals, and ac_fixed's arithmetic rules."""
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

import test_source_validator as helpers
from m2isar.backends.coredsl2.utils import fixed_type_str, value_str
from m2isar.backends.coredsl2.writer import gen_cdsl_code
from m2isar.diagnostics import M2ValidationError
from m2isar.frontends.coredsl2.constant_expressions import fixed_literal
from m2isar.frontends.coredsl2.parser import main as parse
from m2isar.metamodel import behav, load_model, type_info
from m2isar.metamodel.type_info import TypeKind
from m2isar.metamodel.utils import fixed_point
from m2isar.metamodel.utils.fixed_point import FixedFormat
from m2isar.metamodel.utils.fixed_point import fixed_point_uses
from m2isar.transforms.infer_types.transform import infer_types
from m2isar.transforms.validate_behav.validate import validate_behav

# ac_fixed<W, I, S>::rt<W2, I2, S2> from ac_fixed.h, as (op, left, right, result).
RESULT_FORMATS = [
    ('*', FixedFormat(16, 4, True), FixedFormat(8, 1, True), FixedFormat(24, 5, True)),
    ('+', FixedFormat(16, 4, True), FixedFormat(8, 1, True), FixedFormat(17, 5, True)),
    ('+', FixedFormat(8, 2, False), FixedFormat(8, 2, True), FixedFormat(10, 4, True)),
    ('-', FixedFormat(8, 2, False), FixedFormat(8, 2, False), FixedFormat(9, 3, True)),
    ('+', FixedFormat(32, 13, True), FixedFormat(1, -1, False), FixedFormat(33, 14, True)),
    ('/', FixedFormat(16, 4, True), FixedFormat(8, 2, True), FixedFormat(23, 11, True)),
    ('/', FixedFormat(16, 4, False), FixedFormat(4, 6, False), FixedFormat(16, 2, False)),
    ('*', FixedFormat(8, 8, False), FixedFormat(8, 1, True), FixedFormat(16, 9, True)),
]

LITERALS = [
    ('0.75', Fraction(3, 4), 2, 0),
    ('1.5', Fraction(3, 2), 2, 1),
    ('2.0', Fraction(2), 2, 2),
    ('0.125', Fraction(1, 8), 1, -2),
    ('0.0', Fraction(0), 1, 1),
    ('1.5e3', Fraction(1500), 11, 11),
    ('1.25E+1', Fraction(25, 2), 5, 4),
]

# Function bodies valid at the source level.
VALID = [
    'void f() { fixed<16, 4> x = 0; fixed<16, 4> y = -0.5; }',
    'void f() { fixed<8, -2, false> x = 0.0625; }',
    'void f(fixed<8, 1> a, fixed<16, 4> b) { fixed<24, 5> p = a * b; }',
    'void f(fixed<8, 1> a, fixed<8, 1> b) { fixed<9, 2> s = a + b; fixed<9, 2> d = a - b; }',
    'void f(fixed<8, 1> a) { fixed<9, 2> n = -a; fixed<8, 1> p = +a; }',
    'void f(fixed<8, 1> a) { fixed<8, 1> s = a >> 1; s = a << 2; }',
    'void f(fixed<8, 1> a, signed<8> i) { bool b = a < 0.5 && a != i; if (a) {} }',
    'void f(fixed<8, 1> a, bool c) { fixed<9, 2> t = c ? a : 1.0; }',
    'void f(fixed<8, 1> a) { signed<8> i = (signed<8>)a; unsigned<8> bits = a[7:0]; unsigned<1> bit = a[7]; }',
    'void f(fixed<16, 4> a, unsigned<16> bits) { a[15:0] = bits; a = (fixed<16, 4>)bits; }',
    'void f(fixed<24, 8> acc, fixed<16, 8> p) { acc += p; acc -= p; acc *= p; acc >>= 2; }',
    'fixed<16, 8> f(fixed<8, 4> a) { return a; }',
    'void f(signed<8> i) { fixed<16, 12> x = i; }',
    'void f() { fixed<16, 4, true, AC_RND_CONV, AC_SAT> x = 0; fixed<8, 1, false, AC_RND> y = 0.5; fixed<8, 4, 1> z = 1; }',
    'void f(fixed<16, 4> a) { fixed<8, 2, true, AC_RND, AC_SAT> s = (fixed<8, 2, true, AC_RND, AC_SAT>)a; }',
    'void f(fixed<8, 1, true, AC_RND, AC_SAT_SYM> a) { fixed<8, 1> b = a; a = b; }',
    # casts between integer and fixed point reinterpret the bits, at equal widths
    'void f(unsigned<32> w) { fixed<16, 1> lo = (fixed<16, 1>)w[15:0]; fixed<16, 1> hi = (fixed<16, 1>)w[31:16]; '
    'unsigned<32> r = (unsigned<32>)(fixed<32, 2, true, AC_RND, AC_SAT>)(lo * hi); }',
    # literal operands convert the value, whatever their width
    'void f() { fixed<16, 4> a = (fixed<16, 4>)3; fixed<16, 4> b = (fixed<16, 4>)-1; fixed<16, 4> c = (fixed<16, 4>)(2); }',
    # signed fixed-point constants, -1.0 being the least value of fixed<8, 1>
    'void f() { fixed<8, 1> x = -1.0; fixed<8, 1> y = (-0.5); fixed<8, 1> a[2] = {-1.0, 0.5}; }',
    # a compound assignment converts the operator's result by the target's modes; the operand need not fit
    'void f(fixed<8, 1> q, fixed<4, 1> r) { q += 1; q -= 0.75; q *= r; q /= 2; q <<= 3; q >>= 2; }',
]

# (function body, issue)
INVALID = [
    ('void f(fixed<8, 1> a) { fixed<8, 1> x = a & a; }', 'InvalidOperationType'),
    ('void f(fixed<8, 1> a) { fixed<8, 1> x = a % 2; }', 'InvalidOperationType'),
    ('void f(fixed<8, 1> a) { fixed<8, 1> x = ~a; }', 'InvalidOperationType'),
    ('void f(fixed<8, 1> a) { a++; }', 'InvalidOperationType'),
    ('void f(fixed<8, 1> a) { fixed<8, 1> x = a << a; }', 'InvalidOperationType'),
    ('void f(fixed<8, 1> a) { fixed<8, 1> x = (signed)a; }', 'InvalidCast'),
    ('void f(fixed<8, 1> a) { a <<= a; }', 'InvalidOperationType'),
    ('void f(fixed<8, 1> a) { a <<= 0.5; }', 'InvalidOperationType'),
    ('void f(fixed<8, 1> a, fixed<8, 1> b) { a = a + b; }', 'InvalidAssignmentType'),
    ('void f(fixed<16, 4> a) { fixed<16, 8> x = a; }', 'InvalidAssignmentType'),
    ('void f(fixed<8, 1> a) { fixed<8, 1, false> x = a; }', 'InvalidAssignmentType'),
    ('void f(fixed<8, 1> a) { signed<8> x = a; }', 'InvalidAssignmentType'),
    ('void f() { fixed<8, 1> x = 1.0; }', 'InvalidAssignmentType'),
    ('void f() { fixed<8, 1> x = -2.0; }', 'InvalidAssignmentType'),
    ('void f() { fixed<8, 1> a[2] = {1.0, 0}; }', 'InvalidAssignmentType'),
    ('void f() { fixed<8, 4> x = 0.1; }', 'InvalidFixedPointLiteral'),
    ('void f() { fixed<8, 4> x = 0.5f; }', 'InvalidFixedPointLiteral'),
    ('void f() { fixed<0, 0> x = 0; }', 'InvalidIntegerTypeSize'),
    ('void f() { fixed<16, 4, true, AC_ROUND> x = 0; }', 'InvalidFixedPointType'),
    ('void f() { fixed<16, 4, true, AC_RND, AC_TRN> x = 0; }', 'InvalidFixedPointType'),
    ('void f() { fixed<16, 4, 2> x = 0; }', 'InvalidFixedPointType'),
    ('void f(unsigned<32> x) { fixed<16, 1> q = (fixed<16, 1>)x; }', 'InvalidCast'),
    ('void f(fixed<8, 1> a) { signed<4> i = (signed<4>)a; }', 'InvalidCast'),
    ('void f(unsigned<8> x) { fixed<16, 1> q = (fixed<16, 1>)(x + 1); }', 'InvalidCast'),
]

MODEL = '''
Core FX {
    architectural_state {
        register unsigned<32> X[32] [[is_main_reg]];
        register fixed<8, 1> weight_q[4] = {0.5, -0.25, -1.0, 0};
        register fixed<16, 4> bias = -0.5;
        register fixed<12, 4, true, AC_RND, AC_SAT> scale = 1.5;
        register fixed<8, 0, false> gain[2];
    }
    functions {
        fixed<9, 2> mac(fixed<8, 1> a, fixed<8, 1> b) { return a + b; }
    }
    instructions {
        DENSEFX {
            encoding: 7'b0000101 :: rs2[4:0] :: rs1[4:0] :: 3'b000 :: rd[4:0] :: 7'b0001011;
            behavior: {
                fixed<32, 13> acc = bias;
                for (int i = 0; i < 4; i++) {
                    fixed<16, 4> elem = (fixed<16, 4>)X[rs1][15:0];
                    acc += elem * weight_q[i];
                }
                fixed<33, 13> half = acc * 0.5;
                X[rd] = (unsigned<32>)(fixed<32, 13>)(acc - 0.25);
            }
        }
    }
}
'''


def fixed(kind, size, int_bits):
    return type_info.FixedType(kind, size, int_bits)


def nodes(node):
    """Every behavior node below ``node``, depth first."""
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from nodes(item)
    elif isinstance(node, behav.BaseNode):
        yield node
        for value in vars(node).values():
            yield from nodes(value)


class FixedPointRulesTest(unittest.TestCase):
    def test_result_formats_follow_ac_fixed(self):
        for op, left, right, result in RESULT_FORMATS:
            with self.subTest(op=op, left=left, right=right):
                self.assertEqual(fixed_point.fixed_result(op, left, right), result)

    def test_integers_read_as_fixed_point(self):
        self.assertEqual(fixed_point.fixed_format(type_info.PrimitiveType(TypeKind.INT, 8)), FixedFormat(8, 8, True))
        self.assertEqual(fixed_point.fixed_format(fixed(TypeKind.UFIXED, 8, -2)), FixedFormat(8, -2, False))
        self.assertIsNone(fixed_point.fixed_format(type_info.PrimitiveType(TypeKind.VOID, 0)))

    def test_convertible_only_without_loss(self):
        convertible = fixed_point.fixed_convertible
        self.assertTrue(convertible(FixedFormat(8, 1, True), FixedFormat(16, 4, True)))
        self.assertTrue(convertible(FixedFormat(8, 1, False), FixedFormat(9, 2, True)))
        self.assertFalse(convertible(FixedFormat(8, 1, False), FixedFormat(8, 1, True)))  # integer bit
        self.assertFalse(convertible(FixedFormat(8, 1, True), FixedFormat(8, 1, False)))  # sign
        self.assertFalse(convertible(FixedFormat(24, 5, True), FixedFormat(24, 8, True)))  # fraction bits

    def test_holds_value(self):
        fmt = FixedFormat(8, 1, True)
        self.assertTrue(fixed_point.fixed_holds_value(fmt, Fraction(-1)))
        self.assertTrue(fixed_point.fixed_holds_value(fmt, Fraction(127, 128)))
        self.assertFalse(fixed_point.fixed_holds_value(fmt, 1))
        self.assertFalse(fixed_point.fixed_holds_value(fmt, Fraction(1, 256)))
        self.assertTrue(fixed_point.fixed_holds_value(FixedFormat(4, 6, False), 60))
        self.assertFalse(fixed_point.fixed_holds_value(FixedFormat(4, 6, False), 2))

    def test_names_leave_out_default_arguments(self):
        trn, rnd = type_info.QuantizationMode.AC_TRN, type_info.QuantizationMode.AC_RND
        wrap, sat = type_info.OverflowMode.AC_WRAP, type_info.OverflowMode.AC_SAT
        for ty, source, model in [
            (fixed(TypeKind.FIXED, 16, 4), 'fixed<16, 4>', 'FIXED<16,4>'),
            (fixed(TypeKind.UFIXED, 8, -2), 'fixed<8, -2, false>', 'UFIXED<8,-2>'),
            (type_info.FixedType(TypeKind.FIXED, 16, 4, rnd), 'fixed<16, 4, true, AC_RND>', 'FIXED<16,4,AC_RND>'),
            (type_info.FixedType(TypeKind.FIXED, 16, 4, trn, sat), 'fixed<16, 4, true, AC_TRN, AC_SAT>',
             'FIXED<16,4,AC_TRN,AC_SAT>'),
            (type_info.FixedType(TypeKind.UFIXED, 16, 4, rnd, wrap), 'fixed<16, 4, false, AC_RND>', 'UFIXED<16,4,AC_RND>'),
        ]:
            with self.subTest(source=source):
                self.assertEqual((ty.source_name(), str(ty)), (source, model))

    def test_literals(self):
        for text, value, width, int_bits in LITERALS:
            with self.subTest(text=text):
                self.assertEqual(fixed_literal(text), (value, width, int_bits))
        for text in ('0.1', '1.5f', '2.0L'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                fixed_literal(text)


class FixedPointSourceTest(unittest.TestCase):
    validate = helpers.SourceValidatorTest.validate
    error = helpers.SourceValidatorTest.error

    def test_valid_functions(self):
        for body in VALID:
            with self.subTest(body=body):
                self.validate('Core C { functions { ' + body + ' } }')

    def test_invalid_functions(self):
        for body, issue in INVALID:
            with self.subTest(body=body):
                self.error('Core C { functions { ' + body + ' } }', issue)

    def test_state(self):
        self.validate('Core C { architectural_state { register fixed<8, 1> W[2] = {0.5, -1.0}; } }')
        self.validate('Core C { architectural_state { register fixed<8, 0, false, AC_RND_INF, AC_SAT_ZERO> G = 0.5; } }')
        self.validate('Core C { architectural_state { unsigned int N = 12; register fixed<N, 4> R; } }')
        self.error('Core C { architectural_state { register fixed<8, 1> R = 1.0; } }', 'InvalidAssignmentType')
        self.error('Core C { architectural_state { fixed<8, 1> P = 0.5; } }', 'InvalidIsaParameterType')


class FixedPointModelTest(unittest.TestCase):
    def build(self, source, *arguments):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'fx.core_desc'
        path.write_text(source)
        parse([str(path), *arguments])
        return load_model(Path(directory.name) / 'gen_model' / 'fx.m2isarmodel')

    def test_lowered_types(self):
        model = self.build(MODEL, '--validate')
        core = model.cores['FX']
        self.assertEqual(str(core.register_banks['weight_q'].ty), 'ARRAY<FIXED<8,1>, 4>')
        self.assertEqual(core.register_banks['weight_q']._initval,
                         {0: Fraction(1, 2), 1: Fraction(-1, 4), 2: Fraction(-1), 3: 0})
        self.assertEqual(core.register_banks['bias']._initval, {None: Fraction(-1, 2)})
        self.assertEqual(str(core.register_banks['scale'].ty), 'FIXED<12,4,AC_RND,AC_SAT>')
        self.assertEqual(str(core.register_banks['gain'].ty), 'ARRAY<UFIXED<8,0>, 2>')
        self.assertEqual(str(core.functions['mac'].ty.return_type), 'FIXED<9,2>')

        operation = next(iter(core.instructions.values())).operation
        types = {str(node.ty) for node in nodes(operation) if isinstance(node, behav.BinaryOperation)}
        self.assertLessEqual({'FIXED<24,5>', 'FIXED<33,14>', 'FIXED<33,13>'}, types)
        literals = {node.value: str(node.ty) for node in nodes(operation)
                    if isinstance(node, behav.Literal) and isinstance(node.ty, type_info.FixedType)}
        self.assertEqual(literals, {Fraction(1, 2): 'UFIXED<1,0>', Fraction(1, 4): 'UFIXED<1,-1>'})
        casts = [(str(node.ty), node.reinterpret) for node in nodes(operation) if isinstance(node, behav.TypeConv)]
        self.assertEqual(casts, [('FIXED<16,4>', True), ('UINT<32>', True), ('FIXED<32,13>', False)])

    def test_cast_carries_the_target_type(self):
        model = self.build('Core C { functions { fixed<16, 4, true, AC_RND, AC_SAT> f(unsigned<16> x) '
                           '{ return (fixed<16, 4, true, AC_RND, AC_SAT>)x; } } }', '--validate')
        function = model.cores['C'].functions['f']
        self.assertEqual(str(function.ty.return_type), 'FIXED<16,4,AC_RND,AC_SAT>')
        conversion = next(node for node in nodes(function.operation) if isinstance(node, behav.TypeConv))
        self.assertEqual((conversion.data_type, conversion.size), (TypeKind.FIXED, 16))
        self.assertEqual(str(conversion.fixed_type), 'FIXED<16,4,AC_RND,AC_SAT>')
        self.assertEqual(str(conversion.ty), 'FIXED<16,4,AC_RND,AC_SAT>')
        self.assertTrue(conversion.reinterpret)

    def test_which_casts_reinterpret(self):
        model = self.build('Core C { functions { void f(unsigned<8> x, fixed<8, 1> q) { '
                           'fixed<8, 1> a = (fixed<8, 1>)x; unsigned<8> b = (unsigned<8>)q; '
                           'fixed<8, 4> c = (fixed<8, 4>)q; fixed<16, 4> d = (fixed<16, 4>)3; '
                           'fixed<16, 4> e = (fixed<16, 4>)(-1); fixed<8, 1> g = (fixed<8, 1>)0.5; } } }', '--validate')
        casts = [(str(node.ty), node.literal_operand, node.reinterpret)
                 for node in nodes(model.cores['C'].functions['f'].operation) if isinstance(node, behav.TypeConv)]
        self.assertEqual(casts, [('FIXED<8,1>', False, True), ('UINT<8>', False, True), ('FIXED<8,4>', False, False),
                                 ('FIXED<16,4>', True, False), ('FIXED<16,4>', True, False),
                                 ('FIXED<8,1>', True, False)])

    def test_constant_casts(self):
        model = self.build('Core C { architectural_state { unsigned<8> B = 64; '
                           'register fixed<8, 1> half = (fixed<8, 1>)B; '
                           'register fixed<16, 4> three = (fixed<16, 4>)3; } }', '--validate')
        registers = model.cores['C'].register_banks
        self.assertEqual(registers['half']._initval, {None: Fraction(1, 2)})  # bits 64 read as Q7: 64/128
        self.assertEqual(registers['three']._initval, {None: Fraction(3)})  # a literal converts by value

    def test_operation_results_use_default_modes(self):
        model = self.build('Core C { functions { void f(fixed<8, 1, true, AC_RND, AC_SAT> a, signed<4> i) '
                           '{ fixed<9, 2> s = a + a; fixed<8, 1, true, AC_RND, AC_SAT> t = a >> i; } } }', '--validate')
        operations = {node.op.value: str(node.ty) for node in nodes(model.cores['C'].functions['f'].operation)
                      if isinstance(node, behav.BinaryOperation)}
        self.assertEqual(operations, {'+': 'FIXED<9,2>', '>>': 'FIXED<8,1,AC_RND,AC_SAT>'})

    def test_model_validation_without_source_validation(self):
        for body, issue in [
            ('void f(fixed<8, 1> a, fixed<8, 1> b) { a = a + b; }', 'InvalidAssignmentType'),
            ('void f(fixed<8, 1> a) { signed<8> x = a; }', 'InvalidAssignmentType'),
            ('void f(fixed<8, 1> a) { fixed<8, 1> x = (signed)a; }', 'InvalidCast'),
            ('void f(fixed<8, 1> a) { a++; }', 'InvalidOperationType'),
            ('void f(unsigned<32> x) { fixed<16, 1> q = (fixed<16, 1>)x; }', 'InvalidCast'),
            ('void f(fixed<8, 1> a) { signed<4> i = (signed<4>)a; }', 'InvalidCast'),
            ('void f() { fixed<8, 1> x = -2.0; }', 'InvalidAssignmentType'),
            ('void f() { fixed<8, 1> a[2] = {1.0, 0}; }', 'InvalidAssignmentType'),
        ]:
            with self.subTest(body=body):
                model = self.build('Core C { functions { ' + body + ' } }')
                with self.assertRaises(M2ValidationError) as caught:
                    validate_behav(model, None)
                self.assertEqual(caught.exception.issue_code, 'com.minres.coredsl.' + issue)
        for body in VALID:
            with self.subTest(body=body):
                validate_behav(self.build('Core C { functions { ' + body + ' } }'), None)

    def test_type_inference_rejects_invalid_operators(self):
        for body in ('void f(fixed<8, 1> a) { fixed<8, 1> x = a & a; }',
                     'void f(fixed<8, 1> a) { fixed<8, 1> x = ~a; }',
                     'void f(fixed<8, 1> a) { fixed<8, 1> x = a << a; }'):
            with self.subTest(body=body):
                model = self.build('Core C { functions { ' + body + ' } }', '--no-infer-types')
                with self.assertRaises(M2ValidationError) as caught:
                    infer_types(model)
                self.assertEqual(caught.exception.issue_code, 'com.minres.coredsl.InvalidOperationType')

    def test_fixed_point_uses(self):
        model = self.build(MODEL)
        self.assertEqual(fixed_point_uses(model.cores['FX']),
                         ['register weight_q', 'register bias', 'register scale', 'register gain', 'function mac',
                          'instruction DENSEFX'])
        plain = self.build('Core C { architectural_state { register unsigned<32> X[32]; } }')
        self.assertEqual(fixed_point_uses(plain.cores['C']), [])

    def test_coredsl_writer_round_trip(self):
        model = self.build(MODEL, '--validate')
        text = gen_cdsl_code(model, with_includes=False)
        for line in ('register fixed<8, 1> weight_q[4] = {0.5, -0.25, -1.0, 0};',
                     'register fixed<12, 4, true, AC_RND, AC_SAT> scale = 1.5;',
                     'register fixed<8, 0, false> gain[2];',
                     'fixed<9, 2> mac(fixed<8, 1> a, fixed<8, 1> b)'):
            self.assertIn(line, text)
        again = self.build(text, '--validate')
        first, second = model.cores['FX'], again.cores['FX']
        for name, register in first.register_banks.items():
            self.assertEqual(str(second.register_banks[name].ty), str(register.ty))
            self.assertEqual(second.register_banks[name]._initval, register._initval)
        self.assertEqual(str(second.functions['mac'].ty.return_type), 'FIXED<9,2>')

        def fixed_nodes(core):  # Group left out: the writer parenthesizes every operand
            operation = next(iter(core.instructions.values())).operation
            return sorted((type(node).__name__, str(node.ty), str(getattr(node, 'value', '')))
                          for node in nodes(operation)
                          if isinstance(node.ty, type_info.FixedType) and not isinstance(node, behav.Group))
        self.assertEqual(fixed_nodes(second), fixed_nodes(first))

    def test_coredsl_writer_keeps_conversion_modes(self):
        source = ('Core C { functions { fixed<16, 4, true, AC_RND, AC_SAT> f(unsigned<16> x) '
                  '{ return (fixed<16, 4, true, AC_RND, AC_SAT>)x; } } }')
        text = gen_cdsl_code(self.build(source, '--validate'), with_includes=False)
        self.assertIn('(fixed<16, 4, true, AC_RND, AC_SAT>)', text)
        conversion = next(node for node in nodes(self.build(text, '--validate').cores['C'].functions['f'].operation)
                          if isinstance(node, behav.TypeConv))
        self.assertEqual(str(conversion.fixed_type), 'FIXED<16,4,AC_RND,AC_SAT>')

    def test_parameterized_function_signature(self):
        source = ('Core C { architectural_state { unsigned int I = 1; } '
                  'functions { void f(fixed<8, I> a) { fixed<16, 2> y = a * a; } } }')
        model = self.build(source, '--validate')
        product = next(node for node in nodes(model.cores['C'].functions['f'].operation)
                       if isinstance(node, behav.BinaryOperation))
        self.assertEqual(str(product.ty), 'FIXED<16,2>')
        text = gen_cdsl_code(model, with_includes=False)
        self.assertIn('void f(fixed<8, 1> a)', text)
        self.build(text, '--validate')

    def test_coredsl_writer_keeps_reinterpreting_casts(self):
        # K is folded into the literal 16384; written bare, the cast would read back as converting it
        source = ('Core C { architectural_state { unsigned<16> K = 16384; } functions { '
                  'fixed<16, 1> f() { return (fixed<16, 1>)K; } } }')
        text = gen_cdsl_code(self.build(source, '--validate'), with_includes=False)
        self.assertIn('(fixed<16, 1>)((unsigned<16>)(16384))', text)
        cast = next(node for node in nodes(self.build(text, '--validate').cores['C'].functions['f'].operation)
                    if isinstance(node, behav.TypeConv))
        self.assertTrue(cast.reinterpret)
        self.assertFalse(cast.literal_operand)

    def test_coredsl_writer_strings(self):
        for value, text in [(Fraction(-3, 4), '-0.75'), (Fraction(2), '2.0'), (Fraction(5, 2), '2.5'),
                            (Fraction(1, 1024), '0.0009765625'), (7, '7')]:
            self.assertEqual(value_str(value), text)
        for ty, text in [(fixed(TypeKind.FIXED, 16, 4), 'fixed<16, 4>'),
                         (fixed(TypeKind.UFIXED, 8, -2), 'fixed<8, -2, false>'),
                         (type_info.FixedType(TypeKind.FIXED, 12, 4, type_info.QuantizationMode.AC_RND),
                          'fixed<12, 4, true, AC_RND>'),
                         (type_info.FixedType(TypeKind.UFIXED, 8, 0, type_info.QuantizationMode.AC_TRN,
                                              type_info.OverflowMode.AC_SAT), 'fixed<8, 0, false, AC_TRN, AC_SAT>')]:
            self.assertEqual(fixed_type_str(ty), text)


if __name__ == '__main__':
    unittest.main()
