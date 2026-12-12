"""投影连接初始化失败时保留首因和仍需回收的物理连接。"""
import sqlite3


def close_failed_factory(conn, error, *, assign=setattr):
    try:
        conn.close()
    except BaseException as cleanup:
        assign(error, "sqlite_cleanup_error", cleanup)
        assign(error, "sqlite_unclosed_factory_connection", conn)


def readonly_rows(connect, path, *, timeout, assign=setattr):
    # 只在工厂中设置行类型。每次借用仍由调用方配置事务和读取预算。
    conn = connect(path, read_only=True, timeout=timeout, reusable=True)
    try:
        conn.row_factory = sqlite3.Row
        return conn
    except BaseException as error:
        close_failed_factory(conn, error, assign=assign)
        raise
