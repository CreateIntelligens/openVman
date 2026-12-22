#!/usr/bin/env bash
# Deploy the images CI published for one `main` commit to this host, by digest.
#
# 正式站不再用 `:latest` + watchtower：watchtower 只看 `:latest` 有沒有變，不管是誰推的
# （2026-12-05 入侵就是這樣上線的）。這支腳本只接受 `main` 上 CI 全綠的 commit，用 CI
# 打的 commit SHA tag 解析出 digest，寫進 docker-compose.override.yml 釘住，再逐一重建
# 有變的服務；容器健康檢查或對外 HTTP 檢查沒過、或中途被中斷，就把動過的服務退回原本的 digest。
#
#   ./scripts/deploy-prod.sh --dry-run        # 只列出會換哪些服務
#   ./scripts/deploy-prod.sh                  # 部署 origin/main 最新 commit（會先問）
#   ./scripts/deploy-prod.sh --sha <commit> --yes
#
# Exit codes: 0 done or nothing to do, 1 failed (rolled back when possible),
# 2 usage or wrong checkout, 3 CI for that commit has not finished yet.
set -euo pipefail

REPO_SLUG="CreateIntelligens/openVman"
REGISTRY="ghcr.io/createintelligens"
HEALTH_TIMEOUT="${DEPLOY_HEALTH_TIMEOUT:-600}"
POLL_SECONDS="${DEPLOY_POLL_SECONDS:-3}"
SETTLE_SECONDS="${DEPLOY_SETTLE_SECONDS:-15}"
EDGE_URL="${DEPLOY_EDGE_URL:-https://127.0.0.1:8787}"
# gh attestation 要 gh 2.49 以上；主機上的系統 gh 太舊時用 DEPLOY_GH_BIN 指到新版。
GH_BIN="${DEPLOY_GH_BIN:-gh}"
# 只接受 main 分支上這支 workflow 簽的 attestation：其他分支的 workflow 也推得了 GHCR tag，
# 但簽不出這個身分。
SIGNER_IDENTITY="https://github.com/CreateIntelligens/openVman/.github/workflows/docker-publish.yml@refs/heads/main"
# compose 結構檔：正式站 checkout 的這些檔要跟目標 commit 一樣，新 image 才不會配到舊設定。
COMPOSE_FILES=(docker-compose.yml)

# 服務 → image。順序就是重建順序：先後端，再 Brain（api-chat 先、api 後，對話不會同時斷），
# 最後前端。
SERVICES=(backend gateway-worker embedding api-chat api avatar-pipeline avatar admin)
declare -A IMAGE_OF=(
  [backend]=openvman-backend
  [gateway-worker]=openvman-backend
  [embedding]=openvman-embedding
  [api-chat]=openvman-api
  [api]=openvman-api
  [avatar-pipeline]=openvman-avatar-pipeline
  [avatar]=openvman-avatar
  [admin]=openvman-admin
)

usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; }

dry_run=0 assume_yes=0 sha=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry_run=1 ;;
    --yes) assume_yes=1 ;;
    --sha)
      # 空字串不能當成「最新」：--sha "$未設定的變數" 本來是要退版。
      [ $# -ge 2 ] && [ -n "$2" ] || { echo "--sha needs a commit hash" >&2; exit 2; }
      sha="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

# OPENVMAN_DIR 指向正式站那份 checkout（compose 專案、override、.env 都在那裡）；
# 沒設就用腳本所在的 repo。
cd "${OPENVMAN_DIR:-$(dirname "$0")/..}"
REPO_DIR="$PWD"
OVERRIDE="$REPO_DIR/docker-compose.override.yml"
LOG_DIR="$REPO_DIR/logs"
LOG="$LOG_DIR/deploy-prod.log"

# 寫 log 失敗（磁碟滿、權限）不能讓部署或退回半途結束。
log() {
  local line
  line="$(date '+%F %T') $*"
  printf '%s\n' "$line" >&2 || true
  printf '%s\n' "$line" 2>/dev/null >>"$LOG" || true
}
die() { log "ERROR: $1"; exit "${2:-1}"; }

# 只在正式站那份 checkout 跑：worktree（例如 .worktree/dev）是另一個 compose 專案，
# 在那裡跑會把開發環境換成正式 image、蓋掉它自己的 override。
[ "$(git rev-parse --git-dir)" = "$(git rev-parse --git-common-dir)" ] \
  || die "$REPO_DIR is a worktree; run this in the production checkout" 2
[ "$(git rev-parse --abbrev-ref HEAD)" = main ] \
  || die "$REPO_DIR is not on main; run this in the production checkout" 2
mkdir -p "$LOG_DIR/deploy-backups"
# docker compose 的輸出附加到 log；log 寫不進去時改丟掉，不能讓重導向失敗連帶指令沒跑。
CMD_LOG="$LOG"
{ : 2>/dev/null >>"$CMD_LOG"; } 2>/dev/null || CMD_LOG=/dev/null

# 同一台主機同時只跑一次部署（定時跑與手動跑撞在一起時，後到的直接退出）。
exec 9>"$(git rev-parse --git-common-dir)/deploy-prod.lock"
flock -n 9 || die "another deploy is running"

for tool in "$GH_BIN" docker python3 curl; do
  command -v "$tool" >/dev/null || die "$tool not found"
done
"$GH_BIN" attestation verify --help >/dev/null 2>&1 \
  || die "$GH_BIN has no 'attestation verify' (needs gh >= 2.49); set DEPLOY_GH_BIN"

if [ -z "$sha" ]; then
  sha="$(git ls-remote origin refs/heads/main | cut -f1)"
  [ -n "$sha" ] || die "cannot read origin/main"
fi
[[ "$sha" =~ ^[0-9a-f]{7,40}$ ]] || die "--sha must be a commit hash" 2
git rev-parse --verify -q "$sha^{commit}" >/dev/null || git fetch -q origin main \
  || die "cannot fetch origin/main"
sha="$(git rev-parse --verify -q "$sha^{commit}")" || die "unknown commit $sha" 2

# 新 image 要配上同一個 commit 的 compose 設定（env、volumes、ports）；不一樣就先更新 checkout。
if ! git diff --quiet HEAD "$sha" -- "${COMPOSE_FILES[@]}"; then
  die "${COMPOSE_FILES[*]} differs between this checkout ($(git rev-parse --short HEAD)) and ${sha:0:8}; git pull --ff-only and ./scripts/up.sh first" 2
fi

# --- CI gate: every workflow run on main for this commit must have succeeded. ---
# 不分事件：push、手動 workflow_dispatch（也會重標 :<sha>）、dynamic（例如 CodeQL）都算。
# 唯一的例外是 Dependabot 自己的更新工作：它不檢查這個 commit，只是在開升級 PR，有套件升不上去
# 就回報失敗；算進來的話，沒辦法升級的套件會一直擋住部署。只認 GitHub 內建那支的完整路徑。
# 只有曾經是 main 最新一筆、自己有 CI run 的 commit 才部署得了（--sha 退版也一樣）。
runs_json="$(gh api "repos/$REPO_SLUG/actions/runs?head_sha=$sha&per_page=100")" \
  || die "cannot list CI runs for $sha"
ci_result="$(python3 -c '
import json, sys
runs = [r for r in json.load(sys.stdin).get("workflow_runs", []) if r.get("head_branch") == "main"
        and r.get("path") != "dynamic/dependabot/dependabot-updates"]
publish = [r for r in runs if r.get("name") == "Docker Publish"]
if not publish:
    print("missing -")
elif any(r.get("status") != "completed" for r in runs):
    print("pending -")
else:
    bad = sorted({r.get("name", "?").replace(" ", "_") for r in runs if r.get("conclusion") != "success"})
    print(("failed:" + ",".join(bad)) if bad else "ok", max(publish, key=lambda r: r["run_number"])["id"])
' <<<"$runs_json")" || die "cannot read CI runs for $sha"
read -r ci_state publish_run <<<"$ci_result"
case "$ci_state" in
  ok) ;;
  pending) log "CI for ${sha:0:8} is still running"; exit 3 ;;
  # 剛合進 main、run 還沒排上時也是這樣；不是 main 的 commit 會一直停在這裡。
  missing) log "no Docker Publish run on main for ${sha:0:8} yet"; exit 3 ;;
  *) die "CI for ${sha:0:8} did not pass (${ci_state#failed:}); not deploying" ;;
esac

# 只管這台啟用中的服務：用 profile 關掉的（例如改用外部 embedding）不能被這裡點名叫起來。
enabled_services="$(docker compose config --services)" || die "cannot read compose services"
active=()
for svc in "${SERVICES[@]}"; do
  grep -qx "$svc" <<<"$enabled_services" && active+=("$svc")
done
[ "${#active[@]}" -gt 0 ] || die "none of ${SERVICES[*]} is enabled in this compose project"

# --- Resolve target digests from the commit SHA tag CI pushed. ---
declare -A TARGET
for image in $(for s in "${active[@]}"; do echo "${IMAGE_OF[$s]}"; done | sort -u); do
  digest="$(docker buildx imagetools inspect "$REGISTRY/$image:$sha" \
    --format '{{json .Manifest.Digest}}' 2>/dev/null | tr -d '"')" || true
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] \
    || die "$REGISTRY/$image:$sha not found in GHCR"
  TARGET[$image]="$digest"
done

running_digests() {
  local id image_id digests
  id="$(docker compose ps -q "$1")" || return 1
  [ -n "$id" ] || return 0
  image_id="$(docker inspect "$id" --format '{{.Image}}')" || return 1
  digests="$(docker image inspect "$image_id" \
    --format '{{range .RepoDigests}}{{println .}}{{end}}')" || return 1
  sed -n "s#^$REGISTRY/${IMAGE_OF[$1]}@##p" <<<"$digests"
}

pinned_in_override() {
  # 逐服務比對 "  <svc>:" 下一行，backend 與 gateway-worker 的 image 行一樣也不會混淆。
  [ -f "$OVERRIDE" ] && grep -A1 -x "  $1:" "$OVERRIDE" \
    | grep -qx "    image: $REGISTRY/${IMAGE_OF[$1]}@${TARGET[${IMAGE_OF[$1]}]}"
}

declare -A PREV
changed=() pin_only=()
for svc in "${active[@]}"; do
  want="${TARGET[${IMAGE_OF[$svc]}]}"
  have="$(running_digests "$svc")" || die "cannot inspect the running $svc container"
  PREV[$svc]="$(head -1 <<<"$have")"
  if ! grep -qx "$want" <<<"$have"; then
    changed+=("$svc")
    log "plan: $svc ${PREV[$svc]:-<not running>} -> $want"
  elif ! pinned_in_override "$svc"; then
    # 已經跑著這一版，只是 override 還沒釘；這次不重啟，但 compose 設定變了，
    # 下次 ./scripts/up.sh 會重建它。
    pin_only+=("$svc")
    log "plan: $svc already runs $want; pin only (next ./scripts/up.sh will recreate it)"
  fi
done

# override 的內容。digest_of 給每個服務要釘的 digest；空的就不釘（沿用 compose 的 tag）。
render_override() {
  local header="$1" svc d
  echo "# Generated by scripts/deploy-prod.sh — do not edit by hand."
  echo "# $header"
  echo "# 部署別的版本：./scripts/deploy-prod.sh --sha <commit>"
  echo "services:"
  for svc in "${SERVICES[@]}"; do
    d="$(digest_of "$svc")"
    [ -n "$d" ] || continue
    echo "  $svc:"
    echo "    image: $REGISTRY/${IMAGE_OF[$svc]}@$d"
  done
  # watchtower 停用：放進一個沒人啟用的 profile，./scripts/up.sh 也不會把它叫起來。
  echo "  watchtower:"
  echo "    profiles: [\"disabled-use-deploy-prod\"]"
}
write_override() {
  render_override "$1" >"$OVERRIDE.tmp"
  mv "$OVERRIDE.tmp" "$OVERRIDE"
}
target_digest() { [ -n "${TARGET[${IMAGE_OF[$1]}]+x}" ] && echo "${TARGET[${IMAGE_OF[$1]}]}" || true; }

backup_override() {
  backup="$LOG_DIR/deploy-backups/override-$(date +%Y%m%d-%H%M%S).yml"
  if [ -f "$OVERRIDE" ]; then cp -p "$OVERRIDE" "$backup"; else : >"$backup"; fi
}

if [ "${#changed[@]}" -eq 0 ]; then
  if [ "${#pin_only[@]}" -eq 0 ]; then
    log "up to date with ${sha:0:8}"
  elif [ "$dry_run" -eq 1 ]; then
    log "dry run: would pin ${pin_only[*]} at ${sha:0:8} without restarting"
  else
    backup_override
    digest_of() { target_digest "$1"; }
    write_override "main ${sha} (CI Docker Publish run ${publish_run}), pinned $(date '+%F %T %z')."
    log "nothing to restart; pinned ${pin_only[*]} at ${sha:0:8}"
  fi
  exit 0
fi

[ "$dry_run" -eq 1 ] && { log "dry run: would redeploy ${changed[*]} to ${sha:0:8}"; exit 0; }

if [ "$assume_yes" -eq 0 ]; then
  [ -t 0 ] || die "not a terminal; pass --yes to deploy without asking" 2
  read -r -p "Redeploy ${changed[*]} to ${sha:0:8}? [y/N] " answer
  [[ "$answer" =~ ^[Yy]$ ]] || { log "cancelled"; exit 0; }
fi

# --- Pull and inspect every new image before touching a container. ---
# 只比對 2026-12-05 入侵掉包映像的特徵（多一層 /payload.sh），不是一般的安全掃描；
# 真正的保證來自「只部署 main 上 CI 全綠的 commit」。檢查本身失敗一律當成不通過。
has_payload() {
  local cid err
  cid="$(docker create "$1")" || die "cannot create a container from $1"
  if err="$(docker cp "$cid:/payload.sh" - 2>&1 >/dev/null)"; then
    docker rm -fv "$cid" >/dev/null 2>&1 || true
    return 0
  fi
  docker rm -fv "$cid" >/dev/null 2>&1 || true
  grep -qi "could not find" <<<"$err" || die "cannot check $1 for /payload.sh: $err"
  return 1
}
for image in $(for s in "${changed[@]}"; do echo "${IMAGE_OF[$s]}"; done | sort -u); do
  ref="$REGISTRY/$image@${TARGET[$image]}"
  # 先驗 attestation 再拉：證明這個 digest 是 main 上的 Docker Publish 建的或補標的。
  "$GH_BIN" attestation verify "oci://$ref" --owner CreateIntelligens \
    --cert-identity "$SIGNER_IDENTITY" --deny-self-hosted-runners >/dev/null 2>&1 \
    || die "$ref has no build attestation from main's Docker Publish; refusing to deploy"
  docker pull -q "$ref" >/dev/null || die "pull failed: $ref"
  if has_payload "$ref"; then die "$ref contains /payload.sh; refusing to deploy"; fi
  history="$(docker history --no-trunc --format '{{.CreatedBy}}' "$ref")" \
    || die "cannot read the layer history of $ref"
  if grep -qi payload <<<"$history"; then
    die "$ref has a layer that mentions payload; refusing to deploy"
  fi
done

backup_override
digest_of() { target_digest "$1"; }

# --- Rollback: 動過的服務回到部署前「正在跑」的 digest，不是回到舊 override。 ---
# 舊 override 沒釘的服務會照 compose 的 tag 用本機 :latest，那不一定是原本跑的那一版。
touched=() deploying=0 finished=0
rollback() {
  local why="$1" svc failed=0
  # 退回途中任何一步失敗都要繼續做完，不能被 set -e 打斷，也不能再被訊號打斷。
  set +e
  trap '' INT TERM HUP
  log "rolling back ${touched[*]} ($why)"
  rollback_digest() {
    local s="$1" t
    for t in "${touched[@]}"; do
      [ "$t" = "$s" ] && { echo "${PREV[$s]:-}"; return; }
    done
    pinned_digest "$s"
  }
  digest_of() { rollback_digest "$1"; }
  write_override "rolled back from ${sha} ($why), $(date '+%F %T %z')." || failed=1
  for svc in "${touched[@]}"; do
    if [ -n "${PREV[$svc]:-}" ]; then
      docker compose up -d --no-deps --force-recreate "$svc" >>"$CMD_LOG" 2>&1 || { failed=1; log "rollback of $svc failed"; }
    else
      # 部署前沒在跑：退回就是停掉它。
      docker compose stop "$svc" >>"$CMD_LOG" 2>&1 || { failed=1; log "stopping $svc failed"; }
    fi
  done
  if [ "$failed" -eq 0 ]; then
    log "rolled back ${touched[*]} to the digests running before the deploy"
  else
    log "ROLLBACK INCOMPLETE: check ${touched[*]} by hand (previous override: $backup)"
  fi
}
# 部署前 override 裡每個服務釘的 digest（沒釘就空），給退回時沒動過的服務沿用。
pinned_digest() {
  [ -s "$backup" ] || return 0
  grep -A1 -x "  $1:" "$backup" | sed -n "s#^    image: $REGISTRY/${IMAGE_OF[$1]}@##p" | head -1 || true
}
on_exit() {
  local rc=$?
  if [ "$deploying" -eq 1 ] && [ "$finished" -eq 0 ]; then
    rollback "exit $rc before the deploy finished"
    [ "$rc" -ne 0 ] || rc=1
  fi
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

deploying=1
write_override "main ${sha} (CI Docker Publish run ${publish_run}), deployed $(date '+%F %T %z')."
log "deploying ${sha:0:8} (run $publish_run): ${changed[*]}; previous override saved to $backup"

container_ready() {
  local svc="$1" id state health restarts
  id="$(docker compose ps -q "$svc")" || return 2
  [ -n "$id" ] || return 2
  state="$(docker inspect "$id" --format '{{.State.Status}}')" || return 2
  health="$(docker inspect "$id" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}')" || return 2
  restarts="$(docker inspect "$id" --format '{{.RestartCount}}')" || return 2
  [ "$restarts" -eq 0 ] || { log "$svc restarted $restarts time(s)"; return 1; }
  [ "$state" = running ] || return 2
  case "$health" in
    healthy) return 0 ;;
    unhealthy) log "$svc is unhealthy"; return 1 ;;
    none)
      # 沒有 healthcheck 的服務：撐過 SETTLE_SECONDS 沒重啟才算起來了。
      sleep "$SETTLE_SECONDS"
      [ "$(docker inspect "$id" --format '{{.RestartCount}} {{.State.Status}}' 2>/dev/null)" = "0 running" ] && return 0
      log "$svc did not stay up"; return 1 ;;
    *) return 2 ;;
  esac
}

edge_ok() {
  # backend 沒有 healthcheck，worker 一直掛也不會讓容器重啟；從對外入口確認真的能用。
  local path code
  for path in /api/v1/health /admin/; do
    code="$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 "$EDGE_URL$path" || true)"
    [ "$code" = 200 ] || return 1
  done
}

wait_ready() {
  local svc="$1" deadline=$((SECONDS + HEALTH_TIMEOUT)) rc
  while [ "$SECONDS" -lt "$deadline" ]; do
    rc=0; container_ready "$svc" || rc=$?
    [ "$rc" -eq 1 ] && return 1
    if [ "$rc" -eq 0 ] && edge_ok; then return 0; fi
    sleep "$POLL_SECONDS"
  done
  log "$svc not ready after ${HEALTH_TIMEOUT}s (container or $EDGE_URL checks)"
  return 1
}

for svc in "${changed[@]}"; do
  log "recreating $svc"
  touched+=("$svc")
  if docker compose up -d --no-deps --force-recreate "$svc" >>"$CMD_LOG" 2>&1 && wait_ready "$svc"; then
    log "$svc ready"
    continue
  fi
  die "deploy of ${sha:0:8} failed at $svc"
done

finished=1
log "deployed ${sha:0:8}: ${changed[*]}"
[ "${#pin_only[@]}" -eq 0 ] || log "pinned without restart: ${pin_only[*]} (next ./scripts/up.sh will recreate them)"
