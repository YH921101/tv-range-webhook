from pathlib import Path
source=Path('tests/test_local.py').read_text(encoding='utf-8').replace('/tmp/test_signals.db',str(Path('local-test-signals.db').resolve()).replace('\\','/')).replace('/tmp/test_chart.png',str(Path('local-test-chart.png').resolve()).replace('\\','/'))
exec(compile(source,'tests/test_local.py','exec'),{'__name__':'__main__','__file__':str(Path('tests/test_local.py').resolve())})
