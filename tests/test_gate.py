"""What the gate holds back before a check imports an app; nothing here imports one."""

from pathlib import Path

from arkitekt_lsp.gate import fingerprint, gate

HEADER = "from pathlib import Path\nfrom arkitekt import App\napp = App('demo')\n"


def test_an_app_that_only_declares_is_let_through(tmp_path: Path) -> None:
    (tmp_path / "helpers.py").write_text(
        "def declare(app):\n    app.blok('panel', '<Blok />')\n"
    )
    (tmp_path / "app.py").write_text(
        HEADER
        + "from helpers import declare\n"
        + "HERE = Path(__file__).with_name('panel.bsx')\n"
        + "declare(app)\n"
        + "@app.action\ndef f(x: int) -> int:\n    return heavy(x)\n"
        + "if __name__ == '__main__':\n    heavy(1)\n"
    )

    assert gate(str(tmp_path), None) == []


def test_top_level_work_in_the_app_or_a_module_it_imports_is_found(
    tmp_path: Path,
) -> None:
    (tmp_path / "data.py").write_text(
        "import pandas\nTABLE = pandas.read_excel('x.xlsx')\n"
    )
    (tmp_path / "app.py").write_text(
        HEADER + "import data\nwith open('log') as f:\n    pass\n"
    )

    found = {(Path(f.file).name, f.line): f.what for f in gate(str(tmp_path), None)}

    assert found == {
        ("app.py", 5): "A top-level `with`",
        ("data.py", 2): "`pandas.read_excel(...)`",
    }


def test_trust_holds_while_what_was_found_reads_the_same(tmp_path: Path) -> None:
    app = tmp_path / "app.py"
    app.write_text(HEADER + "import pandas\nT = pandas.read_csv('a.csv')\n")
    before = fingerprint(gate(str(tmp_path), None))

    app.write_text(
        HEADER + "import pandas\n# a comment\nT = pandas.read_csv('a.csv')\n"
    )
    assert fingerprint(gate(str(tmp_path), None)) == before

    app.write_text(HEADER + "import pandas\nT = pandas.read_csv('b.csv')\n")
    assert fingerprint(gate(str(tmp_path), None)) != before
