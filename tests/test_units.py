import hashlib
import textwrap
import unittest

from sorter.units import Unit, UnitRef, code_tokens, extract_refs, extract_units, hash_tokens


class TestExtractUnits(unittest.TestCase):
    def test_extracts_classes_functions_and_methods_in_source_order(self):
        source = textwrap.dedent(
            """\
            import os

            CONSTANT = 1

            def top_level(x):
                return x + 1


            async def fetch(url):
                return url


            class Engine:
                def run(self):
                    return 1

                async def stop(self):
                    return 2

                class Inner:
                    def ping(self):
                        return "pong"
            """
        )
        units = extract_units(source)
        self.assertEqual(
            [(u.kind, u.qualname) for u in units],
            [
                ("function", "top_level"),
                ("function", "fetch"),
                ("class", "Engine"),
                ("method", "Engine.run"),
                ("method", "Engine.stop"),
                ("class", "Engine.Inner"),
                ("method", "Engine.Inner.ping"),
            ],
        )
        by_name = {u.qualname: u for u in units}
        self.assertTrue(by_name["fetch"].is_async)
        self.assertTrue(by_name["Engine.stop"].is_async)
        self.assertFalse(by_name["Engine.run"].is_async)
        self.assertFalse(by_name["Engine"].is_async)

    def test_unit_metadata_and_source_slice(self):
        source = "def top_level(x):\n    return x + 1\n"
        (unit,) = extract_units(source)
        self.assertIsInstance(unit, Unit)
        self.assertEqual(unit.kind, "function")
        self.assertEqual(unit.name, "top_level")
        self.assertEqual(unit.start_line, 1)
        self.assertEqual(unit.end_line, 2)
        self.assertEqual(unit.source, "def top_level(x):\n    return x + 1\n")
        self.assertEqual(
            unit.source_sha256,
            hashlib.sha256(unit.source.encode("utf-8")).hexdigest(),
        )
        self.assertGreater(unit.token_count, 0)

    def test_decorator_is_part_of_unit_span_and_source(self):
        source = textwrap.dedent(
            """\
            class Service:
                @property
                def name(self):
                    return "svc"
            """
        )
        units = extract_units(source)
        method = next(u for u in units if u.qualname == "Service.name")
        self.assertEqual(method.start_line, 2)
        self.assertEqual(method.end_line, 4)
        self.assertEqual(
            method.source,
            "    @property\n    def name(self):\n        return \"svc\"\n",
        )

    def test_conditional_module_and_class_definitions_are_extracted(self):
        source = textwrap.dedent(
            """\
            if True:
                def feature():
                    return 1
            else:
                def fallback():
                    return 2

            class Container:
                try:
                    def method(self):
                        return 1
                except Exception:
                    def method(self):
                        return 2
            """
        )
        units = extract_units(source)
        self.assertEqual(
            [(u.kind, u.qualname) for u in units],
            [
                ("function", "feature"),
                ("function", "fallback"),
                ("class", "Container"),
                ("method", "Container.method"),
                ("method", "Container.method"),
            ],
        )

    def test_nested_function_inside_function_is_not_a_unit(self):
        source = textwrap.dedent(
            """\
            def outer():
                def inner():
                    return 1
                return inner()
            """
        )
        units = extract_units(source)
        self.assertEqual([(u.kind, u.qualname) for u in units], [("function", "outer")])

    def test_constant_only_module_returns_no_units(self):
        self.assertEqual(extract_units("X = 1\nY = X + 2\n"), [])

    def test_syntax_error_is_raised(self):
        with self.assertRaises(SyntaxError):
            extract_units("def broken(:\n    pass\n", filename="broken.py")


class TestNormalization(unittest.TestCase):
    def test_normalized_hash_ignores_comments_formatting_and_blank_lines(self):
        first = textwrap.dedent(
            """\
            def add(a, b):
                # add two numbers
                return a + b
            """
        )
        second = textwrap.dedent(
            """\
            def add(a, b):

                # a different comment
                return a + b
            """
        )
        u1 = extract_units(first)[0]
        u2 = extract_units(second)[0]
        self.assertNotEqual(u1.source_sha256, u2.source_sha256)
        self.assertEqual(u1.normalized_sha256, u2.normalized_sha256)

    def test_normalized_hash_changes_when_code_changes(self):
        u1 = extract_units("def add(a, b):\n    return a + b\n")[0]
        u2 = extract_units("def add(a, b):\n    return a - b\n")[0]
        self.assertNotEqual(u1.normalized_sha256, u2.normalized_sha256)

    def test_code_tokens_drops_layout_and_comments(self):
        tokens = code_tokens("# comment\ndef f():\n    return 1  # tail\n")
        self.assertEqual(tokens, ["def", "f", "(", ")", ":", "return", "1"])
        self.assertEqual(hash_tokens(tokens), hash_tokens(list(tokens)))


class TestExtractRefs(unittest.TestCase):
    def test_imports_calls_bases_and_aliases(self):
        source = textwrap.dedent(
            """\
            import os.path
            import pkg.util as u
            from pkg.other import helper as h

            class Base:
                pass

            class Engine(Base):
                def run(self):
                    return h(u.make()) + self.step()

                def step(self):
                    return 1
            """
        )
        refs = extract_refs(source, filename="pkg/mod.py")
        triples = {(ref.owner_qualname, ref.kind, ref.target_name) for ref in refs}
        self.assertIn((None, "import", "os.path"), triples)
        self.assertIn((None, "import", "pkg.util"), triples)
        self.assertIn((None, "import", "pkg.other.helper"), triples)
        self.assertIn(("Engine", "base", "Base"), triples)
        self.assertIn(("Engine.run", "call", "pkg.other.helper"), triples)
        self.assertIn(("Engine.run", "call", "pkg.util.make"), triples)
        self.assertIn(("Engine.run", "call", "self.step"), triples)
        self.assertTrue(all(isinstance(ref, UnitRef) for ref in refs))
        import_line = next(
            ref.line for ref in refs if ref.kind == "import" and ref.target_name == "os.path"
        )
        self.assertEqual(import_line, 1)

    def test_local_imports_and_relative_imports(self):
        source = textwrap.dedent(
            """\
            from .util import helper
            from ..base import Thing

            def use():
                import json
                return helper(), json.dumps({})
            """
        )
        refs = extract_refs(source, filename="pkg/sub/mod.py")
        self.assertIn((None, "import", "pkg.sub.util.helper"), {
            (ref.owner_qualname, ref.kind, ref.target_name) for ref in refs
        })
        self.assertIn((None, "import", "pkg.base.Thing"), {
            (ref.owner_qualname, ref.kind, ref.target_name) for ref in refs
        })
        triples = {(ref.owner_qualname, ref.kind, ref.target_name) for ref in refs}
        self.assertIn(("use", "import", "json"), triples)
        self.assertIn(("use", "call", "pkg.sub.util.helper"), triples)
        self.assertIn(("use", "call", "json.dumps"), triples)

    def test_class_body_calls_are_not_double_counted_with_methods(self):
        source = textwrap.dedent(
            """\
            class C:
                def m(self):
                    return len([])
            """
        )
        refs = extract_refs(source)
        calls = [ref for ref in refs if ref.kind == "call"]
        self.assertEqual([(ref.owner_qualname, ref.target_name) for ref in calls], [("C.m", "len")])


if __name__ == "__main__":
    unittest.main()
