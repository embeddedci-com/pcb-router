"""The real-board suite should work with read-only source files."""
from pathlib import Path

from regress import regress


def test_legacy_conversion_stays_in_work_dir(tmp_path, monkeypatch):
    src = tmp_path / 'cache' / 'board.kicad_pcb'
    src.parent.mkdir()
    text = '(kicad_pcb (version 4) (net 1 123))'
    src.write_text(text)
    pro = src.with_suffix('.kicad_pro')
    pro.write_text('{}')
    work = tmp_path / 'work'
    monkeypatch.setattr(regress, 'WORK', str(work))
    case = {'name': 'old', 'source': {'local': str(src)}}
    pcb, project = map(Path, regress.original(case))
    assert pcb.parent == project.parent == work / 'old' / 'legacy'
    assert '(net 1 "123")' in pcb.read_text() and project.read_text() == '{}'
    assert src.read_text() == text
    assert set(src.parent.iterdir()) == {src, pro}
