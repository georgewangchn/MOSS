"""容器健康检查入口（M5 D1）：`python -m moss.healthcheck`。

Docker HEALTHCHECK 调用本模块。三态语义与 /api/health 一致：

- ``ok``       —— DB 可读写、推理路径任一可用（Java 有无只影响形式化程度）
- ``degraded`` —— 无 Java 或无 LLM：功能可用，形式化保证 / 抽取降级
- ``down``     —— DB 不可用（唯一判失败的状态）

退出码：0 = ok / degraded / 服务器未起但本地 DB 可用（单机 CLI 场景），
1 = down（compose 会判 unhealthy）。进程退出码不区分 degraded——降级是
预期运行态，不是故障。
"""

import sys


def _http_health() -> dict | None:
    """优先问运行中的 Web 服务（最真实——覆盖 serve 进程本身）。"""
    try:
        import httpx

        from moss.config import get_config
        port = get_config().app.port
        r = httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=3.0)
        if r.status_code == 200:
            return r.json()
    except Exception:
        return None
    return None


def _local_db_ok() -> bool:
    """服务未起时的回退：本地 DB 可打开可查询（Storage 只读探测）。"""
    try:
        from moss.storage import Storage
        st = Storage()
        conn = st._connect()
        try:
            conn.execute("SELECT COUNT(*) FROM decisions").fetchone()
        finally:
            conn.close()
        return True
    except Exception:
        return False


def main() -> int:
    data = _http_health()
    if data is not None:
        return 1 if data.get("status") == "down" else 0
    # Web 未起（或未就绪）：单机 / CLI 场景按本地 DB 判断
    return 0 if _local_db_ok() else 1


if __name__ == "__main__":
    sys.exit(main())
