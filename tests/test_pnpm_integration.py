import json

import openpyxl
import pytest

from fosslight_scanner.fosslight_scanner import run_dependency


@pytest.mark.parametrize('version_fields', [
    {'version': '7.0.0'},
    {'versions': [], 'version': '7.0.0'},
    {'versions': ['7.0.0']},
])
def test_pnpm_registry_alias_with_workspace_name(tmp_path, monkeypatch, version_fields):
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'pnpm-lock.yaml').write_text("lockfileVersion: '9.0'\n", encoding='utf8')
    (project / 'node_modules').mkdir()
    monkeypatch.chdir(project)
    child = {'from': 'is-number@7.0.0', 'version': '7.0.0', 'license': 'Unknown'}
    tree = [{'name': 'consumer', 'path': str(project), 'dependencies': {
        'parent': {'version': '1.0.0', 'dependencies': {'alias-num': child}},
        'alias-num': child,
    }}]
    commands = []

    def pnpm_output(command, **kwargs):
        commands.append(command)
        if command == 'pnpm ls -r --depth -1 -P --json':
            return json.dumps([{'name': 'consumer'}, {'name': 'is-number'}])
        if command == 'pnpm ls -r --depth 0 -P --json':
            return json.dumps(tree)
        if command == 'pnpm licenses list --json -r -P':
            return json.dumps({'MIT': [dict(name='is-number', **version_fields)]})
        if command == 'pnpm ls --json -r --depth Infinity -P --long':
            return json.dumps(tree)
        raise AssertionError(f'Unexpected command: {command}')

    monkeypatch.setattr('fosslight_dependency.package_manager.Pnpm.subprocess.check_output', pnpm_output)
    output = tmp_path / 'output'
    success, result = run_dependency(str(project), str(output), params='-m pnpm', formats=['excel'])
    assert success
    assert result.file_items
    assert len(commands) == 4
    report = next(output.glob('*.xlsx'))
    workbook = openpyxl.load_workbook(report, read_only=True, data_only=True)
    try:
        rows = list(workbook['DEP_FL_Dependency'].iter_rows(min_row=2, values_only=True))
    finally:
        workbook.close()
    matches = [row for row in rows if row[1] == 'pkg:npm/is-number@7.0.0']
    assert len(matches) == 1
    row = matches[0]
    assert row[2:7] == (
        'npm:is-number', '7.0.0', 'MIT',
        'https://www.npmjs.com/package/is-number/v/7.0.0',
        'https://www.npmjs.com/package/is-number',
    )
    assert row[9] == 'direct'
    parent = next(row for row in rows if row[1] == 'pkg:npm/parent@1.0.0')
    assert parent[10] == 'pkg:npm/is-number@7.0.0'
    assert not any('alias-num' in str(value) for row in rows for value in row if value)


def test_pnpm_uninstalled_optional_exclude(tmp_path, monkeypatch):
    project = tmp_path / 'project'
    project.mkdir()
    installed = project / 'node_modules' / 'fsevents'
    installed.mkdir(parents=True)
    (project / 'pnpm-lock.yaml').write_text(
        """
lockfileVersion: '9.0'
packages:
  fsevents@2.3.2:
    optional: true
  left-pad@1.3.0:
    optional: true
""".strip(),
        encoding='utf8')
    monkeypatch.chdir(project)
    tree = [{'name': 'app', 'path': str(project), 'dependencies': {
        'fsevents': {'version': '2.3.2', 'path': str(installed), 'license': 'MIT'},
        'parent': {'version': '1.0.0', 'license': 'MIT', 'dependencies': {
            'fsevents': {'version': '2.3.2', 'license': 'MIT'},
            'left-pad': {'version': '1.3.0', 'license': 'MIT'},
        }},
    }}]

    def pnpm_output(command, **kwargs):
        if command == 'pnpm ls -r --depth -1 -P --json':
            return json.dumps([{'name': 'app'}])
        if command in (
            'pnpm ls -r --depth 0 -P --json',
            'pnpm ls --json -r --depth Infinity -P --long',
        ):
            return json.dumps(tree)
        if command == 'pnpm licenses list --json -r -P':
            return json.dumps({'MIT': [
                {'name': 'fsevents', 'version': '2.3.2'},
                {'name': 'left-pad', 'version': '1.3.0'},
            ]})
        raise AssertionError(f'Unexpected command: {command}')

    monkeypatch.setattr('fosslight_dependency.package_manager.Pnpm.subprocess.check_output', pnpm_output)
    output = tmp_path / 'output'
    success, _ = run_dependency(str(project), str(output), params='-m pnpm', formats=['excel'])
    assert success
    report = next(output.glob('*.xlsx'))
    workbook = openpyxl.load_workbook(report, read_only=True, data_only=True)
    try:
        sheet = workbook['DEP_FL_Dependency']
        header = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
        rows = list(sheet.iter_rows(min_row=2, values_only=True))
    finally:
        workbook.close()
    purl_idx = header.index('Package URL')
    exclude_idx = header.index('Exclude')
    comment_idx = header.index('Comment')
    by_purl = {row[purl_idx]: row for row in rows}
    fsevents = by_purl['pkg:npm/fsevents@2.3.2']
    assert fsevents[exclude_idx] in (None, '')
    assert 'Not Installed' not in (fsevents[comment_idx] or '')
    left_pad = by_purl['pkg:npm/left-pad@1.3.0']
    assert left_pad[exclude_idx] == 'Exclude'
    assert left_pad[comment_idx] == 'transitive / Not Installed'
