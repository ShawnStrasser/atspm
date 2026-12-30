"""A finished app database several tests start from: built once per worker, then each test opens its own copy of the file."""
import shutil

import duckdb
import pytest

_folder = {}


@pytest.fixture(scope='session', autouse=True)
def _saved_apps(tmp_path_factory):
    _folder['saved'] = tmp_path_factory.mktemp('saved')


def copy_of(name, build):
    """A connection to a copy of the database build(path) makes and returns a connection to."""
    saved = _folder['saved'] / f'{name}.duckdb'
    if not saved.exists():
        build(saved).close()
    n = _folder[name] = _folder.get(name, 0) + 1
    mine = _folder['saved'] / f'{name}_{n}'
    mine.mkdir()
    shutil.copy(saved, mine / 'app.duckdb')
    return duckdb.connect(str(mine / 'app.duckdb'))
