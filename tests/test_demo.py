from pathlib import Path

from steward.cli import main


def test_offline_demo_matches_the_readme(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["steward", "demo", str(tmp_path)])
    assert main() == 0
    readme = Path(__file__).resolve().parents[1] / "README.md"
    expected = readme.read_text(encoding="utf-8").split("```text\n", 1)[1].split("```", 1)[0]
    assert capsys.readouterr().out == expected
