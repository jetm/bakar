#!/usr/bin/env bash
# Manual acceptance scenario for `bakar feed import`.
#
# Imports every per-target RPM set into a scratch feed, checks the pooled
# counts, the idempotent re-import and the refusal of a set with an extra
# unlisted RPM, then serves the scratch feed on loopback and runs
# `avocado install` against it from an existing project.
#
# Usage:
#   validate-feed-import.sh --sets DIR --scripts DIR --project DIR \
#     [--channel private] [--release 2026] [--repo-id PATTERN]
#
#   --sets      one subdirectory per target: RPMs plus rpm-md metadata
#   --scripts   a meta-avocado scripts directory
#   --project   an existing avocado project directory (nothing is generated)
#   --repo-id   avocado repository id of the -ext repository; @TARGET@ is
#               replaced by the target name (default: @TARGET@-ext)
#
# The script never reads or writes the configured feed root: bakar runs with
# HOME pointed into the scratch directory, so no user config applies.
set -euo pipefail

SETS=""
SCRIPTS=""
PROJECT=""
CHANNEL="private"
RELEASE="2026"
REPO_ID_PATTERN="@TARGET@-ext"
BAKAR_BIN=${BAKAR_BIN:-bakar}

usage() {
	echo "usage: $0 --sets DIR --scripts DIR --project DIR [--channel private] [--release 2026] [--repo-id PATTERN]" >&2
	exit 2
}

while [[ $# -gt 0 ]]; do
	case "$1" in
	--sets | --scripts | --project | --channel | --release | --repo-id)
		[[ $# -ge 2 ]] || usage
		case "$1" in
		--sets) SETS=$2 ;;
		--scripts) SCRIPTS=$2 ;;
		--project) PROJECT=$2 ;;
		--channel) CHANNEL=$2 ;;
		--release) RELEASE=$2 ;;
		--repo-id) REPO_ID_PATTERN=$2 ;;
		esac
		shift 2
		;;
	*) usage ;;
	esac
done
[[ -d $SETS && -d $SCRIPTS && -d $PROJECT ]] || usage

SCRATCH=""
SERVER_PID=""
CHECKS_RUN=0
CHECKS_PLANNED=0
FAILED=0
MISSING_TOOL=""

# shellcheck disable=SC2329 # invoked through the EXIT trap
cleanup() {
	local rc=$?
	if [[ -n $SERVER_PID ]]; then
		# The server leads its own session (setsid), so its pgid is its pid.
		if [[ "$(ps -o pgid= -p "$SERVER_PID" 2>/dev/null | tr -d ' ')" == "$SERVER_PID" ]]; then
			kill -- "-$SERVER_PID" 2>/dev/null || true
		fi
		wait "$SERVER_PID" 2>/dev/null || true
	fi
	if [[ -n $SCRATCH && -d $SCRATCH ]]; then
		if [[ ${VALIDATE_KEEP_SCRATCH:-0} == 1 ]]; then
			echo "scratch kept for diagnosis: $SCRATCH"
		else
			rm -rf -- "$SCRATCH"
		fi
	fi
	echo "checks: $CHECKS_RUN/$CHECKS_PLANNED run"
	exit "$rc"
}
trap cleanup EXIT

# check NAME STATUS: STATUS is 0 for pass.
check() {
	CHECKS_RUN=$((CHECKS_RUN + 1))
	if [[ $2 -eq 0 ]]; then
		echo "ok   $1"
	else
		echo "FAIL $1"
		FAILED=1
	fi
}

rpm_count() {
	find "$1" -type f -name '*.rpm' | wc -l
}

has_rpm() {
	[[ -n "$(find "$1" -type f -name "$2" -print -quit)" ]]
}

# Byte-level listing of the feed: every path, then every file's hash.
feed_listing() {
	[[ -d $FEED ]] || return 0
	find "$FEED" -print | LC_ALL=C sort
	find "$FEED" -type f -print0 | LC_ALL=C sort -z | xargs -0 --no-run-if-empty sha256sum
}

pooled_count() {
	sed -n 's/.*newly pooled: \([0-9][0-9]*\).*/\1/p' "$1" | head -n 1
}

run_import() {
	local src=$1 target=$2 out=$3
	HOME="$SCRATCH/home" COLUMNS=200 "$BAKAR_BIN" feed import "$src" \
		--release "$RELEASE" --channel "$CHANNEL" --repo "target/$target-ext" \
		--scripts "$SCRIPTS" -w "$WORKSPACE" >"$out" 2>&1
}

TARGETS=()
for d in "$SETS"/*/; do
	[[ -d $d ]] || continue
	TARGETS+=("$(basename "$d")")
done
if [[ ${#TARGETS[@]} -eq 0 ]]; then
	echo "no target subdirectories under --sets" >&2
	exit 2
fi

# Planned: 3 per target (import, count, re-import), 2 for the extra-RPM
# refusal, 1 per target for ros-jazzy-runtime and 1 more per zed target.
CHECKS_PLANNED=$((3 * ${#TARGETS[@]} + 2 + ${#TARGETS[@]}))
for t in "${TARGETS[@]}"; do
	if has_rpm "$SETS/$t" 'ros-jazzy-zed-runtime*.rpm'; then
		CHECKS_PLANNED=$((CHECKS_PLANNED + 1))
	fi
done

if ! command -v createrepo_c >/dev/null 2>&1; then
	echo "SKIP: createrepo_c not found"
	exit 0
fi
if ! command -v "$BAKAR_BIN" >/dev/null 2>&1; then
	echo "$BAKAR_BIN not found (set BAKAR_BIN to the bakar executable)" >&2
	exit 2
fi

mkdir -p /var/tmp/claude-code
SCRATCH=$(mktemp -d /var/tmp/claude-code/validate-feed-import.XXXXXX)
WORKSPACE="$SCRATCH/workspace"
mkdir -p "$WORKSPACE" "$SCRATCH/home" "$SCRATCH/logs"
# bakar's feed root defaults to <workspace>/_feed when no user config names one.
FEED="$WORKSPACE/_feed"

# 1. Import every set and check the pooled count.
for t in "${TARGETS[@]}"; do
	out="$SCRATCH/logs/import-$t.txt"
	rc=0
	run_import "$SETS/$t" "$t" "$out" || rc=$?
	check "import $t exits 0" "$rc"
	want=$(rpm_count "$SETS/$t")
	got=$(pooled_count "$out")
	rc=0
	[[ -n $got && $got -eq $want ]] || rc=1
	check "import $t newly pooled equals the set's RPM count" "$rc"
done

# 2. A repeated import pools nothing new.
first=${TARGETS[0]}
for t in "${TARGETS[@]}"; do
	out="$SCRATCH/logs/reimport-$t.txt"
	rc=0
	run_import "$SETS/$t" "$t" "$out" || rc=$?
	got=$(pooled_count "$out")
	[[ $rc -eq 0 && ${got:-x} == "0" ]] || rc=1
	check "re-import $t reports newly pooled: 0" "$rc"
done

# 3. A copy of one set with an extra unlisted RPM is refused and leaves the
# feed untouched.
EXTRA="$SCRATCH/extra-set"
mkdir -p "$EXTRA"
cp -a "$SETS/$first/." "$EXTRA/"
src_rpm=$(find "$EXTRA" -type f -name '*.rpm' -print -quit)
cp -- "$src_rpm" "$EXTRA/unlisted-extra-package.rpm"
feed_listing >"$SCRATCH/feed-before.txt"
rc=0
run_import "$EXTRA" "$first" "$SCRATCH/logs/extra.txt" || rc=$?
[[ $rc -eq 1 ]] && rc=0 || rc=1
check "import of a set with an extra unlisted RPM exits 1" "$rc"
feed_listing >"$SCRATCH/feed-after.txt"
rc=0
cmp -s "$SCRATCH/feed-before.txt" "$SCRATCH/feed-after.txt" || rc=1
check "feed is byte-identical after the refused import" "$rc"

# 4. Serve the scratch feed on loopback and install from an avocado project.
for tool in avocado docker; do
	if ! command -v "$tool" >/dev/null 2>&1; then
		echo "SKIP: $tool not found"
		MISSING_TOOL=$tool
		break
	fi
done

if [[ -z $MISSING_TOOL ]]; then
	PORT=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
	setsid python3 -m http.server "$PORT" --bind 127.0.0.1 --directory "$FEED" \
		>"$SCRATCH/logs/server.txt" 2>&1 &
	SERVER_PID=$!
	for _ in $(seq 1 50); do
		if curl -fsS -o /dev/null "http://127.0.0.1:$PORT/" 2>/dev/null; then
			break
		fi
		sleep 0.1
	done

	for t in "${TARGETS[@]}"; do
		repo_id=${REPO_ID_PATTERN//@TARGET@/$t}
		url="http://127.0.0.1:$PORT/$RELEASE/$CHANNEL/target/$t-ext/"
		out="$SCRATCH/logs/install-$t.txt"
		rc=0
		(cd -- "$PROJECT" && avocado install -t "$t" --dnf-arg "--setopt=$repo_id.baseurl=$url") >"$out" 2>&1 || rc=$?
		ok=$rc
		[[ $rc -eq 0 ]] && ! grep -q 'ros-jazzy-runtime' "$out" && ok=1
		check "avocado install resolves ros-jazzy-runtime for $t" "$ok"
		if has_rpm "$SETS/$t" 'ros-jazzy-zed-runtime*.rpm'; then
			ok=$rc
			[[ $rc -eq 0 ]] && ! grep -q 'ros-jazzy-zed-runtime' "$out" && ok=1
			check "avocado install resolves ros-jazzy-zed-runtime for $t" "$ok"
		fi
	done
fi

if [[ -n $MISSING_TOOL ]]; then
	echo "consumer step not run: $MISSING_TOOL not found" >&2
	if [[ $CHECKS_RUN -gt 0 ]]; then
		exit 1
	fi
	exit 0
fi

exit "$FAILED"
