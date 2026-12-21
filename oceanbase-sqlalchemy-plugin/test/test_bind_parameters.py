"""Binding regressions at the SQLAlchemy-to-DBAPI boundary, without a server."""

import importlib
import re
import sys
import types
from unittest import mock

import pytest
import sqlalchemy as sa


@pytest.fixture(params=["cx_oracle", "cx_oceanbase"])
def dbapi_engine(request, monkeypatch):
    # Package initialization eagerly imports the optional native driver. Only
    # stub that import; execution below uses SQLAlchemy's real dialect/context.
    with mock.patch.dict(
        sys.modules, {"cx_Oceanbase": types.ModuleType("cx_Oceanbase")}
    ):
        importlib.import_module("oceanbase_sqlalchemy." + request.param)

    dbapi = mock.Mock(paramstyle="named", version="8.3.0")
    dbapi.__future__ = types.SimpleNamespace(dml_ret_array_val=False)
    dbapi.Error = type("DBAPIError", (Exception,), {})
    dbapi.DatabaseError = type("DatabaseError", (dbapi.Error,), {})
    cursor = dbapi.connect.return_value.cursor.return_value
    cursor.description = None
    cursor.rowcount = 1

    engine = sa.create_engine("oceanbase+" + request.param + "://", module=dbapi)
    # Bypass server discovery, while retaining compilation, parameter mapping,
    # pre_exec, and the actual execute/executemany calls into the mock DBAPI.
    monkeypatch.setattr(engine.dialect, "initialize", lambda connection: None)
    try:
        yield engine, cursor
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "name, rendered_name",
    [
        ("姓名", '"姓名"'),
        ("p姓名", '"p姓名"'),
        ("姓名_1", '"姓名_1"'),
        ("start", "start"),
        ("START", "START"),
        ("end", "end"),
        ("p_name", "p_name"),
    ],
)
def test_text_bind_names_and_parameter_keys(dbapi_engine, name, rendered_name):
    engine, cursor = dbapi_engine
    with engine.connect() as connection:
        connection.execute(sa.text("UPDATE demo SET name=:" + name), {name: "张三"})

    cursor.execute.assert_called_once_with(
        "UPDATE demo SET name=:" + rendered_name, {rendered_name: "张三"}
    )


def test_mixed_and_repeated_binds_reuse_statement(dbapi_engine):
    engine, cursor = dbapi_engine
    statement = sa.text(
        "UPDATE demo SET name=:姓名, alias=:p姓名 "
        "WHERE id BETWEEN :start AND :end OR name=:姓名"
    )
    expected_sql = (
        'UPDATE demo SET name=:"姓名", alias=:"p姓名" '
        'WHERE id BETWEEN :start AND :end OR name=:"姓名"'
    )
    with engine.connect() as connection:
        for value in ["张三", "李四"]:
            connection.execute(
                statement, {"姓名": value, "p姓名": value, "start": 1, "end": 2}
            )

    assert cursor.execute.call_args_list == [
        mock.call(
            expected_sql, {'"姓名"': value, '"p姓名"': value, "start": 1, "end": 2}
        )
        for value in ["张三", "李四"]
    ]


def test_executemany_maps_every_parameter_set(dbapi_engine):
    engine, cursor = dbapi_engine
    with engine.connect() as connection:
        connection.execute(
            sa.text("UPDATE demo SET name=:姓名 WHERE id=:start"),
            [{"姓名": "张三", "start": 1}, {"姓名": "李四", "start": 2}],
        )

    cursor.executemany.assert_called_once_with(
        'UPDATE demo SET name=:"姓名" WHERE id=:start',
        [{'"姓名"': "张三", "start": 1}, {'"姓名"': "李四", "start": 2}],
    )


@pytest.mark.parametrize("operation", ["insert", "update"])
def test_generated_dml_binds(dbapi_engine, operation):
    engine, cursor = dbapi_engine
    table = sa.Table(
        "demo",
        sa.MetaData(),
        sa.Column("姓名", sa.String(20)),
        sa.Column("start", sa.String(20)),
    )
    statement = getattr(table, operation)()
    with engine.connect() as connection:
        connection.execute(statement, {"姓名": "张三", "start": "before"})

    expected_sql = {
        "insert": 'INSERT INTO demo ("姓名", "start") VALUES (:"姓名", :start)',
        "update": 'UPDATE demo SET "姓名"=:"姓名", "start"=:start',
    }[operation]
    cursor.execute.assert_called_once_with(
        expected_sql, {'"姓名"': "张三", "start": "before"}
    )


@pytest.mark.parametrize("name", ["姓名", "p姓名", "start"])
def test_explicit_quote_preserves_unicode_and_reserved_word_fix(dbapi_engine, name):
    engine, cursor = dbapi_engine
    statement = sa.text("UPDATE demo SET name=:" + name).bindparams(
        sa.bindparam(name, quote=True)
    )
    rendered_name = "start" if name == "start" else '"' + name + '"'
    with engine.connect() as connection:
        connection.execute(statement, {name: "张三"})

    cursor.execute.assert_called_once_with(
        "UPDATE demo SET name=:" + rendered_name, {rendered_name: "张三"}
    )


@pytest.mark.parametrize("name", ["123start", "_name"])
def test_ascii_prefix_normalization(dbapi_engine, name):
    engine, cursor = dbapi_engine
    rendered_name = "D" + name if sa.__version__.startswith("2.") else name
    with engine.connect() as connection:
        connection.execute(sa.text("UPDATE demo SET name=:" + name), {name: "value"})

    cursor.execute.assert_called_once_with(
        "UPDATE demo SET name=:" + rendered_name, {rendered_name: "value"}
    )


def test_expanding_reserved_word_bind(dbapi_engine):
    engine, cursor = dbapi_engine
    statement = sa.text("UPDATE demo SET name=:value WHERE id IN :start").bindparams(
        sa.bindparam("start", expanding=True)
    )
    with engine.connect() as connection:
        connection.execute(statement, {"value": "changed", "start": [1, 2]})

    cursor.execute.assert_called_once_with(
        "UPDATE demo SET name=:value WHERE id IN (:start_1, :start_2)",
        {"value": "changed", "start_1": 1, "start_2": 2},
    )


def assert_supported_bind_names(sql, parameters):
    names = re.findall(r':("[^"]+"|[^\s,()=]+)', sql)
    assert set(names) == parameters.keys()
    assert all(
        name.startswith('"') or re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", name)
        for name in names
    )
    return names


@pytest.mark.parametrize("operator", ["in_", "notin_"])
def test_unicode_column_expanding_binds(dbapi_engine, operator):
    engine, cursor = dbapi_engine
    flag = sa.column("状态flag", sa.CHAR(2))
    if sa.__version__.startswith("1.3."):
        statement = sa.select([flag])
    else:
        statement = sa.select(flag)
    statement = statement.where(
        sa.or_(flag == "否", flag.is_(None), getattr(flag, operator)(("是", "否")))
    )
    with engine.connect() as connection:
        connection.execute(statement).close()

    sql, parameters = cursor.execute.call_args[0]
    names = assert_supported_bind_names(sql, parameters)
    assert names[0] == '"状态flag_1"'
    assert [parameters[name] for name in names] == ["否", "是", "否"]


@pytest.mark.parametrize("quote", [None, True])
def test_repeated_expanding_bind_with_different_list_lengths(dbapi_engine, quote):
    engine, cursor = dbapi_engine
    listed = sa.bindparam("p姓名", expanding=True, type_=sa.String(), quote=quote)
    statement = sa.text(
        'SELECT 1 FROM demo WHERE "姓名" IN :p姓名 OR "别名" IN :p姓名'
    ).bindparams(listed)
    with engine.connect() as connection:
        for values in (["张三", "李四"], [], ["王五"]):
            connection.execute(statement, {"p姓名": values}).close()
            sql, parameters = cursor.execute.call_args[0]
            names = assert_supported_bind_names(sql, parameters)
            assert [parameters[name] for name in names] == values * 2
            assert all(name.isascii() for name in names)


def test_unicode_tuple_expanding_binds_keep_type_processors(dbapi_engine):
    class PrefixString(sa.types.TypeDecorator):
        impl = sa.String
        cache_ok = True

        def process_bind_param(self, value, dialect):
            return "name:" + value

    engine, cursor = dbapi_engine
    if sa.__version__.startswith("1.3."):
        name_type = sa.String()
        expected = ["张三", 21, "李四", 32]
        statement = sa.select([sa.literal_column("1")])
    else:
        name_type = PrefixString()
        expected = ["name:张三", 21, "name:李四", 32]
        statement = sa.select(sa.literal_column("1"))
    pair = sa.tuple_(sa.column("姓名", name_type), sa.column("年龄", sa.Integer))
    listed = sa.bindparam("姓名年龄", expanding=True, type_=pair.type)
    statement = statement.where(pair.in_(listed))
    with engine.connect() as connection:
        connection.execute(
            statement, {"姓名年龄": [("张三", 21), ("李四", 32)]}
        ).close()

    sql, parameters = cursor.execute.call_args[0]
    names = assert_supported_bind_names(sql, parameters)
    assert [parameters[name] for name in names] == expected


def test_unicode_expansion_does_not_shadow_other_binds(dbapi_engine):
    engine, cursor = dbapi_engine
    statement = sa.text(
        'SELECT 1 FROM demo WHERE "姓名" IN :姓名列表 AND "别名" IN :别名列表 '
        "AND id = :OB_LIST0_1_1"
    ).bindparams(
        sa.bindparam("姓名列表", ["张三", "李四"], expanding=True),
        sa.bindparam("别名列表", ["小张", "小李"], expanding=True),
        sa.bindparam("OB_LIST0_1_1", 42),
    )
    with engine.connect() as connection:
        connection.execute(statement).close()

    sql, parameters = cursor.execute.call_args[0]
    names = assert_supported_bind_names(sql, parameters)
    assert len(set(names)) == len(names)
    assert [parameters[name] for name in names] == ["张三", "李四", "小张", "小李", 42]
    assert names[-1] == "OB_LIST0_1_1"


@pytest.mark.skipif(
    sa.__version__.startswith("1.3."), reason="Exercises SQLAlchemy 1.4+ bind escaping"
)
@pytest.mark.parametrize(
    "separator",
    [
        " ",
        pytest.param(
            ".",
            marks=pytest.mark.skipif(
                not sa.__version__.startswith("2."),
                reason="Dot escaping requires SQLAlchemy 2.x",
            ),
        ),
    ],
)
def test_unicode_expansion_does_not_shadow_escaped_binds(dbapi_engine, separator):
    engine, cursor = dbapi_engine
    listed = sa.bindparam("名单", ["张三"], expanding=True)
    existing = sa.bindparam(f"ob{separator}list0_1_1", 42)
    statement = sa.select(sa.literal_column("1")).where(
        sa.column("姓名").in_(listed), sa.column("id") == existing
    )
    with engine.connect() as connection:
        connection.execute(statement).close()

    sql, parameters = cursor.execute.call_args[0]
    names = assert_supported_bind_names(sql, parameters)
    assert len(set(names)) == len(names)
    assert [parameters[name] for name in names] == ["张三", 42]


def test_unicode_expansion_does_not_shadow_implicit_update_binds(dbapi_engine):
    engine, cursor = dbapi_engine
    table = sa.table(
        "demo", sa.column("姓名", sa.String()), sa.column("ob_list0_1_1", sa.Integer)
    )
    listed = sa.bindparam("名单", ["张三", "李四"], expanding=True)
    statement = table.update().where(table.c["姓名"].in_(listed))
    with engine.connect() as connection:
        connection.execute(statement, {"ob_list0_1_1": 42})

    sql, parameters = cursor.execute.call_args[0]
    names = assert_supported_bind_names(sql, parameters)
    assert len(set(names)) == len(names)
    assert names[0] == "ob_list0_1_1"
    assert [parameters[name] for name in names] == [42, "张三", "李四"]


@pytest.mark.skipif(
    sa.__version__.startswith("1.3."), reason="literal_execute requires SQLAlchemy 1.4"
)
def test_expanding_unicode_literal_execute(dbapi_engine):
    engine, cursor = dbapi_engine
    listed = sa.bindparam("名单", [1, 2], expanding=True, literal_execute=True)
    statement = sa.text("SELECT 1 FROM demo WHERE id IN :名单").bindparams(listed)
    with engine.connect() as connection:
        connection.execute(statement).close()

    cursor.execute.assert_called_once_with("SELECT 1 FROM demo WHERE id IN (1, 2)", {})
