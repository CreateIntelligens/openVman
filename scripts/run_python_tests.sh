#!/usr/bin/env bash
# 在拋棄式容器裡平行跑 Python 測試，不碰執行中的服務。
#   scripts/run_python_tests.sh backend [pytest 參數…]
#   scripts/run_python_tests.sh brain   [pytest 參數…]
# 環境變數：TEST_WORKERS（預設 10）、TEST_IMAGE（預設用正式站容器的 image，沒有就用 dev 的）。
set -euo pipefail

suite="${1:-}"
case "$suite" in
  backend) dir=backend; service=backend; args=() ;;
  brain) dir=brain/api; service=api; args=(-m "not integration") ;;
  *) echo "用法：$0 backend|brain [pytest 參數…]" >&2; exit 2 ;;
esac
shift

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
workers="${TEST_WORKERS:-10}"
image="${TEST_IMAGE:-}"
for container in "openvman-$service-1" "openvman-dev-$service-1"; do
  [ -n "$image" ] || image="$(docker inspect "$container" --format '{{.Config.Image}}' 2>/dev/null || true)"
done
[ -n "$image" ] || { echo "找不到 $service 的 image，請用 TEST_IMAGE 指定" >&2; exit 2; }

if [ "$#" -eq 0 ]; then set -- tests; fi
# 測試大量建立 SQLite 檔，暫存區放記憶體才不會等硬碟；有測試要執行暫存的 script，所以要 exec。
# 逾時放在容器內：從外面中斷 docker run 只會殺掉用戶端，容器會留著繼續跑。
exec docker run --rm --cpus "$workers" --memory 14g \
  --tmpfs /tmp:size=6g,mode=1777,exec \
  -u "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONPATH="/repo/$dir" -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$root:/repo" -w "/repo/$dir" --entrypoint bash "$image" -c '
    workers="$1"; shift
    if python -c "import xdist" 2>/dev/null; then set -- -n "$workers" "$@"
    else echo "這個 image 沒有 pytest-xdist，改為逐項執行" >&2; fi
    exec timeout -k 10 1200 python -m pytest -q -p no:cacheprovider "$@"
  ' _ "$workers" "${args[@]}" "$@"
