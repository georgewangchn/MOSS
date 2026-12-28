#!/usr/bin/env bash
# MOSS 现场安装（M5 #34）——客户机器执行，全程无网络。
#
#   bash install.sh [--no-docker]
#
# 前提：本目录是离线包解开后的内容（moss.tar / wheels/ / dsl/ / manifest.json）。
# 步骤：校验清单 → （docker load | pip 离线回退）→ 渲染 .env → compose up →
#       等待 /api/health ∈ {ok, degraded} → 打印下一步。
# 幂等：重复执行安全（docker load 覆盖同名镜像；.env 已存在则不覆盖）。
set -euo pipefail
cd "$(dirname "$0")"

NO_DOCKER=0
[ "${1:-}" = "--no-docker" ] && NO_DOCKER=1

# 0. 前置检查：manifest
[ -f manifest.json ] || { echo "!! 缺 manifest.json（不是完整的离线包）" >&2; exit 1; }

# 1. 校验清单（逐文件 sha256；一个字节不对即拒）
echo "==> 1/6 校验 manifest"
python3 - <<'PY'
import hashlib, json, sys
from pathlib import Path
m = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
bad = []
for rel, meta in m["files"].items():
    p = Path(rel)
    if not p.is_file():
        bad.append(f"{rel}: 缺失"); continue
    if p.stat().st_size != meta["bytes"]:
        bad.append(f"{rel}: 大小不符"); continue
    if hashlib.sha256(p.read_bytes()).hexdigest() != meta["sha256"]:
        bad.append(f"{rel}: sha256 不符")
if bad:
    print("!! 离线包校验失败：\n  " + "\n  ".join(bad), file=sys.stderr)
    sys.exit(1)
print(f"    OK（{len(m['files'])} files, v{m['version']}）")
PY
VER="$(python3 -c 'import json;print(json.load(open("manifest.json"))["version"])')"
SLIM="$(python3 -c 'import json;print(int(json.load(open("manifest.json")).get("slim",0)))')"
IMAGE="moss:${VER}$( [ "$SLIM" = 1 ] && echo '-slim' || echo '' )"

# 2. 安装：docker load（或 pip 离线回退）
if [ "$NO_DOCKER" = 0 ] && command -v docker >/dev/null 2>&1; then
  echo "==> 2/6 docker load ${IMAGE}"
  docker load -i moss.tar
  HAVE_DOCKER=1
else
  echo "==> 2/6 无 Docker —— pip 离线安装回退（wheels/ 内含全部依赖）"
  HAVE_DOCKER=0
  python3 -m venv /opt/moss/venv 2>/dev/null || true
  /opt/moss/venv/bin/pip install --no-index --find-links=wheelhouse "moss[agent]"
fi

# 3. 渲染 .env（已存在则不动；交互选 LLM 档）
echo "==> 3/6 配置 .env"
if [ -f .env ]; then
  echo "    .env 已存在，跳过（档位修改见 安装手册 §LLM 配置档）"
else
  if [ "$HAVE_DOCKER" = 1 ]; then ENV_TARGET=.env; else ENV_TARGET=/opt/moss/.env; fi
  echo "LLM 配置档：1) ollama（本地，缺省） 2) vllm（内网 GPU） 3) cloud（云 API）"
  printf "选择 [1]: "
  read -r CHOICE
  case "${CHOICE:-1}" in
    2) PROFILE=vllm ;;
    3) PROFILE=cloud ;;
    *) PROFILE=ollama ;;
  esac
  {
    echo "MOSS_LLM_PROFILE=${PROFILE}"
    if [ "$PROFILE" = "vllm" ]; then
      printf "LLM_API_URL="; read -r U; echo "LLM_API_URL=${U}"
      printf "LLM_MODEL=";   read -r M; echo "LLM_MODEL=${M}"
    fi
    if [ "$PROFILE" = "cloud" ]; then
      printf "LLM_API_URL="; read -r U; echo "LLM_API_URL=${U}"
      printf "LLM_API_KEY="; read -r K; echo "LLM_API_KEY=${K}"
      printf "LLM_MODEL=";   read -r M; echo "LLM_MODEL=${M}"
    fi
    echo "APP_PORT=8000"
    echo "MOSS_TZ=Asia/Shanghai"
  } > "$ENV_TARGET"
  echo "    已写 ${ENV_TARGET}（profile=${PROFILE}）"
fi

# 4. 启动
echo "==> 4/6 启动"
if [ "$HAVE_DOCKER" = 1 ]; then
  # compose 文件随源码仓库分发；离线现场最小化为单容器 run
  DATA_DIR="${MOSS_DATA_DIR:-/opt/moss/data}"
  mkdir -p "$DATA_DIR"
  docker run -d --name moss --restart unless-stopped \
    -p "${APP_PORT:-8000}:8000" \
    -v "${DATA_DIR}:/data" \
    --env-file .env \
    "$IMAGE" 2>/dev/null || docker start moss
else
  echo "    pip 回退模式请手动启动：MOSS_HOME=/opt/moss /opt/moss/venv/bin/moss serve"
fi

# 5. 等待健康（ok / degraded 都算安装成功；down 重试）
echo "==> 5/6 等待健康检查"
PORT="${APP_PORT:-8000}"
STATUS=""
for i in $(seq 1 30); do
  STATUS="$(curl -s --max-time 3 "http://127.0.0.1:${PORT}/api/health" \
    | python3 -c 'import json,sys;print(json.load(sys.stdin).get("status",""))' 2>/dev/null || true)"
  case "$STATUS" in
    ok|degraded) echo "    /api/health → ${STATUS}（$([ "$SLIM" = 1 ] && echo '无 JRE，Python-Fallback' || echo 'HermiT')）"; break ;;
    down)        echo "    /api/health → down（DB 异常），重试 $i/30"; sleep 2 ;;
    *)           sleep 2 ;;
  esac
done
case "${STATUS:-}" in
  ok|degraded) ;;
  down)        echo "!! /api/health → down：DB 不可用——docker logs moss 看路径/权限/磁盘" >&2; exit 1 ;;
  *)           echo "!! 30 次未获得健康状态——查看日志：docker logs moss" >&2; exit 1 ;;
esac

# 6. 下一步
echo "==> 6/6 完成"
cat <<EOF

  仪表盘：      http://<本机IP>:${PORT}/
  抽取确认收件箱：http://<本机IP>:${PORT}/inbox
  健康检查：    curl http://127.0.0.1:${PORT}/api/health

  首次操作（详见管理员手册）：
    1. 创建用户与登录：  docker exec -it moss moss user add <用户名>
    2. 摄入文档：        docker exec -it moss moss ingest --file <纪要.txt>
    3. 确认入图：        docker exec -it moss moss review list

  手册：安装 / 运维 / 安全 / 管理员（随交付文档提供）
EOF
