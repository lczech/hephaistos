#!/bin/sh
# Runs the tests of the GUI fuzzed (gui/web/src/test/fuzz.ts): the stand-in for the Server
# answering after random delays, so in any order, and queries refetched at random moments; each
# round with a seed of its own. A failing round names its seed; TEST_FUZZ_SEED=<seed> replays it.
# Usage: scripts/test_gui_fuzzed.sh [rounds [vitest arguments]]
#   default: 5 rounds of the tests in a simulated browser (--project web)
set -u
rounds=${1:-5}
[ $# -gt 0 ] && shift
[ $# -eq 0 ] && set -- --project web
out=$(mktemp -d)
cd "$(dirname "$0")/../gui" || exit 1
# The counts of tests of a round, from the JSON report of vitest (its fields, as Jest has them).
counted='
const report = JSON.parse(require("node:fs").readFileSync(process.argv[1], "utf8"));
const skipped = report.numPendingTests + report.numTodoTests;
console.log(`${report.numPassedTests} passed, ${report.numFailedTests} failed, ${skipped} skipped, of ${report.numTotalTests} tests`);'
failed=""
round=0
while [ "$round" -lt "$rounds" ]; do
    round=$((round + 1))
    seed=${TEST_FUZZ_SEED:-$(od -An -N4 -tu4 /dev/urandom | tr -d ' ')}
    log="$out/$seed.txt"
    json="$out/$seed.json"
    # The log as vitest shows it, uncoloured, as vitest colours where CI is set, and its JSON
    # report for the counts of a round that passed.
    if TEST_FUZZ_SEED=$seed NO_COLOR=1 uv run npm exec -- vitest run "$@" --reporter=default \
        --reporter=json "--outputFile.json=$json" >"$log" 2>&1; then
        echo "round $round, seed $seed: $(uv run node -e "$counted" "$json")"
        rm -f "$log" "$json"
    else
        echo "round $round, seed $seed: failed, see $log"
        # The whole log, as CI keeps no file: the JSON report holds no errors outside a test, as
        # an unhandled rejection, nor anything once vitest itself failed.
        cat "$log"
        failed="$failed $seed"
    fi
done
if [ -n "$failed" ]; then
    echo "failed with seeds:$failed" >&2
    exit 1
fi
