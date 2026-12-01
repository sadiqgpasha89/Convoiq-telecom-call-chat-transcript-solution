#!/usr/bin/env bash
# End-to-end training pipeline, run from anywhere:
#   scripts/train_pipeline.sh                  train + test + evaluate from the data committed in data/
#   scripts/train_pipeline.sh --refresh-data   first rebuild data/ from the pinned upstream sources
# PY selects the interpreter (default: python).
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PY:-python}"

TAU2_REPO=https://github.com/sierra-research/tau2-bench
TAU2_COMMIT=4f1d4e1b18d8eb3a66bb02ec5e6a465319300549
CHURN_URL=https://raw.githubusercontent.com/IBM/telco-customer-churn-on-icp4d/master/data/Telco-Customer-Churn.csv
CHURN_SHA256=16320c9c1ec72448db59aa0a26a0b95401046bef5d02fd3aeb906448e3055e91

if [[ "${1:-}" == "--refresh-data" ]]; then
    work="$(mktemp -d)"
    trap 'rm -rf "$work"' EXIT
    echo "== fetching tau2-bench @ ${TAU2_COMMIT:0:12}"
    git init -q "$work/tau2-bench"
    git -C "$work/tau2-bench" fetch -q --depth 1 "$TAU2_REPO" "$TAU2_COMMIT"
    git -C "$work/tau2-bench" checkout -q FETCH_HEAD
    "$PY" -m convoiq.data.tau2_corpus --tau2-dir "$work/tau2-bench"
    echo "== fetching IBM Telco churn table"
    curl -sSfL --max-time 120 -o "$work/churn.csv" "$CHURN_URL"
    echo "$CHURN_SHA256  $work/churn.csv" | sha256sum -c --quiet -
    cp "$work/churn.csv" data/reference/telco_customer_churn.csv
fi

echo "== name-detection model -> convoiq/privacy/"
"$PY" scripts/train_name_model.py
echo "== production models (all data) -> models/"
"$PY" -m convoiq.training.train_all --split all --out models
echo "== tests"
"$PY" -m pytest tests/v2
echo "== evaluation models (tau2 train tasks only) -> models_eval/"
"$PY" -m convoiq.training.train_all --split train --out models_eval
echo "== evaluation with release gates -> reports/"
"$PY" -m convoiq.evals.runner --models models_eval --out reports
echo "== model cards"
"$PY" scripts/gen_model_cards.py --models models --out docs/MODEL_CARDS.md
