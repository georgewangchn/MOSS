#!/usr/bin/env bash
# MOSS 离线交付包构建（M5 #34）——研发机（联网）执行，客户侧全程离线。
#
#   bash scripts/bundle.sh [--slim] [--skip-docker]
#
# 产物：dist/moss-offline-<version>.tar.gz
#   ├── moss.tar          # docker save 的镜像（--skip-docker 时缺省）
#   ├── wheels/           # moss wheel + 锁定依赖 wheelhouse（无 Docker 时的 pip 回退源）
#   ├── dsl/              # 本体 DSL（resources/ontology）——升级用，不进镜像也随包
#   ├── install.sh        # 现场安装脚本
#   ├── manifest.json     # 逐文件 sha256 清单（install.sh 校验）
#
# 顺序（不可调换）：moss 不在 PyPI，必须先 python -m build 出自身 wheel，
# 再按 requirements.lock 组 wheelhouse，然后才 docker build（COPY 的是离线 wheels）。
set -euo pipefail
cd "$(dirname "$0")/.."

SLIM=0
SKIP_DOCKER=0
for a in "$@"; do
  case "$a" in
    --slim) SLIM=1 ;;
    --skip-docker) SKIP_DOCKER=1 ;;
    *) echo "unknown flag: $a" >&2; exit 2 ;;
  esac
done

VER="$(python -c 'from moss import __version__ as v; print(v)' 2>/dev/null \
  || python -c 'import re;print(re.search(r"__version__ *= *\"([^\"]+)\"", open("src/moss/__init__.py").read()).group(1))')"
echo "==> MOSS ${VER} $( [ $SLIM = 1 ] && echo '(slim, 无 JRE)' || echo '(含 JRE)' )"

rm -rf build dist
mkdir -p build/wheels dist

# 1. moss 自身 wheel（先于依赖下载——镜像与 pip 回退都要用它）
echo "==> 1/5 python -m build（moss wheel）"
python -c 'import build' 2>/dev/null || pip install -q build   # 构建机守卫：build 不在 [dev] extras
python -m build --wheel --outdir build/wheels

# 2. 锁定依赖 wheelhouse（目标平台 manylinux2014 x86_64，容器内 python:3.12-slim）
#    逐 pin 处理：优先下 manylinux 平台 wheel；无平台 wheel 的（纯 Python
#    sdist-only，如 owlready2）本地构建（py3-none-any 跨平台有效）。
#    不能整批回退 `pip wheel -r lock`——那会在构建机（如 macOS）上下/编出
#    宿主平台 wheel（tiktoken / pydantic-core），进镜像必挂。
echo "==> 2/5 pip download（requirements.lock → manylinux wheelhouse）"
PINS="$(mktemp)"
grep -vE '^\s*(#|$)' requirements.lock > "$PINS"
while IFS= read -r pin; do
  if ! pip download "$pin" -d build/wheels \
      --platform manylinux2014_x86_64 --implementation cp \
      --python-version 3.12 --abi cp312 --only-binary=:all: >/dev/null 2>&1; then
    echo "    无 manylinux wheel，本地构建：${pin}"
    pip wheel --no-deps "$pin" -w build/wheels
  fi
done < "$PINS"
rm -f "$PINS"
echo "    wheelhouse：$(ls build/wheels | wc -l | tr -d ' ') wheels"

# 3. docker build（离线 wheels 就地 COPY）
if [ "$SKIP_DOCKER" = 0 ]; then
  echo "==> 3/5 docker build"
  IMAGE="moss:${VER}$( [ $SLIM = 1 ] && echo '-slim' || echo '' )"
  docker build -f "$( [ $SLIM = 1 ] && echo Dockerfile-slim || echo Dockerfile )" -t "$IMAGE" .
  echo "==> 4/5 docker save"
  docker save "$IMAGE" -o build/moss.tar
else
  echo "==> 3-4/5 跳过（--skip-docker）"
fi

# 4. DSL + 安装脚本
echo "==> 5/5 组包"
cp -r src/moss/resources/ontology build/dsl
cp scripts/install.sh build/

# manifest：逐文件 sha256（python 生成——构建机不保证有 jq）
python - <<PY
import hashlib, json
from pathlib import Path
root = Path("build")
files = {}
for p in sorted(root.rglob("*")):
    if p.is_file() and p.name != "manifest.json":
        files[str(p.relative_to(root))] = {
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "bytes": p.stat().st_size,
        }
manifest = {
    "version": "${VER}",
    "slim": ${SLIM},
    "created_at": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
    "files": files,
}
(root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
print(f"    manifest: {len(files)} files")
PY

TARBALL="dist/moss-offline-${VER}$( [ $SLIM = 1 ] && echo '-slim' || echo '' ).tar.gz"
tar czf "$TARBALL" -C build .
echo "==> 完成：${TARBALL}（$(du -h "$TARBALL" | cut -f1)）"
echo "    现场安装：tar xf ${TARBALL} && bash install.sh"
