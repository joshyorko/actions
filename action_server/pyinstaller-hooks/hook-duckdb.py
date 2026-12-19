"""DuckDB resolves its distribution version when its Python package loads."""

from PyInstaller.utils.hooks import copy_metadata

datas = copy_metadata("duckdb")
