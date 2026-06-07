#!/usr/bin/env python3
"""
Evaluation script for traffic violation detection submissions.
Compares a submission JSON file against a ground-truth JSON file.
- All categorical fields are evaluated using macro F1-score.
- Date fields are evaluated using row-level accuracy.
- Description fields are evaluated using the average of CIDEr (normalized) and IDF-weighted BERTScore by default.
- The final score averages the categorical/time mean with the description score.
Usage:
    python evaluate.py <submission.json> [--gt groundtruth.json] [--no-idf] [--eval-subset]
"""
from __future__ import annotations

from pyexpat import model
import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import List, Optional, Tuple
import numpy as np
from sklearn.metrics import f1_score
from bert_score import score as bert_score_fn
import bert_score.utils as _bs_utils
import bert_score.score as _bs_score
# ---------------------------------------------------------------------------
# Monkey-patch: cap model_max_length inside sent_encode to avoid
# OverflowError on Python 3.14 with Rust-backed fast tokenizers.
# The DeBERTa-xlarge-mnli model supports at most 512 tokens anyway,
# so this cap does NOT change evaluation results.
# ---------------------------------------------------------------------------
_original_sent_encode = _bs_utils.sent_encode
def _patched_sent_encode(tokenizer, sent):
    if hasattr(tokenizer, 'model_max_length') and tokenizer.model_max_length > 1_000_000:
        tokenizer.model_max_length = 512
    return _original_sent_encode(tokenizer, sent)
_bs_utils.sent_encode = _patched_sent_encode
_bs_score.sent_encode = _patched_sent_encode
# ---------------------------------------------------------------------------
# CIDEr helpers (self-contained, normalised to [0, 1])
# ---------------------------------------------------------------------------
def _tokenize(text: str) -> list[str]:
    """Simple white-space + punctuation tokenizer, lower-cased."""
    return re.findall(r"\w+", text.lower())
def _compute_ngrams(tokens: list[str], n: int) -> Counter:
    return Counter(tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1))
def _cider_single(candidate: str, reference: str, n: int = 4) -> float:
    """
    Compute a simplified CIDEr-like score between a single candidate and
    a single reference.  Returns a value in roughly [0, 10]; we normalise
    afterwards.
    The implementation follows the original CIDEr-D formulation but with
    a single reference and uniform IDF (since we don't have a corpus of
    reference documents).
    """
    cand_tokens = _tokenize(candidate)
    ref_tokens = _tokenize(reference)
    if not cand_tokens or not ref_tokens:
        return 0.0
    score_sum = 0.0
    for k in range(1, n + 1):
        cand_ngrams = _compute_ngrams(cand_tokens, k)
        ref_ngrams = _compute_ngrams(ref_tokens, k)
        # TF vectors (using shared vocabulary)
        common_keys = set(cand_ngrams.keys()) | set(ref_ngrams.keys())
        if not common_keys:
            continue
        cand_vec = np.array([cand_ngrams.get(ng, 0) for ng in common_keys], dtype=float)
        ref_vec = np.array([ref_ngrams.get(ng, 0) for ng in common_keys], dtype=float)
        norm_c = np.linalg.norm(cand_vec)
        norm_r = np.linalg.norm(ref_vec)
        if norm_c == 0 or norm_r == 0:
            continue
        score_sum += float(np.dot(cand_vec, ref_vec) / (norm_c * norm_r))
    # Average over n-gram orders, scale by 10 (CIDEr convention)
    return (score_sum / n) * 10.0
def cider_norm(candidates: list[str], references: list[str]) -> float:
    """Return the mean CIDEr score normalised to [0, 1]."""
    raw_scores = [
        _cider_single(c, r) for c, r in zip(candidates, references)
    ]
    # CIDEr-D theoretical max is 10; clip just in case
    normalised = [min(s / 10.0, 1.0) for s in raw_scores]
    return float(np.mean(normalised)) if normalised else 0.0
# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
# Fields to skip during evaluation
SKIP_FIELDS = {
    "Comment",
    "start_time",
    "end_time",
    "video_id",
    "clip_name",
    "clip_export_name",
    "is_eval_subset",
}
DESCRIPTION_FIELDS = ("description", "answer_description")
DATE_FIELDS = ("date", "answer_date")
TIME_FIELDS = ("time", "answer_time")
TIME_TOLERANCE_SEC = 7
CLIP_NAME_PATTERN = re.compile(r"^\d{3}_\d{3}\.mp4$")
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EVAL_SUBSET_FIELD = "is_eval_subset"


def _load_json(path: str) -> list | dict:
    """Load a JSON file (must be valid JSON with no comments)."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _truthy_subset_value(value: object) -> bool:
    """Return whether a ground-truth subset marker should be treated as selected."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "eval", "subset", "selected"}


def _load_subset_clip_names(path: str) -> set[str]:
    """Load a subset manifest as a unique set of clip names."""
    data = _load_json(path)
    if isinstance(data, dict):
        raw_clip_names = data.get("clip_names")
    else:
        raw_clip_names = data
    if not isinstance(raw_clip_names, list):
        raise ValueError("Evaluation subset file must be a list or an object with a 'clip_names' list.")

    clip_names: list[str] = []
    for item in raw_clip_names:
        if isinstance(item, dict):
            clip_name = str(item.get("clip_name") or "").strip()
        else:
            clip_name = str(item or "").strip()
        if not clip_name:
            raise ValueError("Evaluation subset file contains a blank clip name.")
        clip_names.append(clip_name)

    unique_clip_names = set(clip_names)
    if len(unique_clip_names) != len(clip_names):
        raise ValueError("Evaluation subset file contains duplicate clip names.")
    return unique_clip_names


def _expected_eval_subset_count(total_count: int) -> int:
    """Return the exact 50% subset size, requiring an even total."""
    if total_count % 2:
        raise ValueError(
            f"Evaluation subset requires exactly 50% of rows, but ground truth has odd row count {total_count}."
        )
    return total_count // 2


def _filter_eval_subset(
    gt_rows: list[dict],
    sub_rows: list[dict],
    subset_file: Optional[str],
    use_flag_subset: bool,
) -> tuple[list[dict], list[dict], dict]:
    """
    Filter aligned rows to the evaluation subset.

    Full-submission validation must happen before this helper is called.
    """
    total_count = len(gt_rows)
    if not subset_file and not use_flag_subset:
        return gt_rows, sub_rows, {
            "enabled": False,
            "source": None,
            "selected_count": total_count,
            "total_count": total_count,
        }

    expected_count = _expected_eval_subset_count(total_count)
    if subset_file:
        subset_clip_names = _load_subset_clip_names(subset_file)
        if not _has_unique_clip_names(gt_rows):
            raise ValueError("Evaluation subset file mode requires unique ground-truth clip_name values.")
        gt_clip_names = {str(row.get("clip_name", "")).strip() for row in gt_rows}
        missing = sorted(subset_clip_names - gt_clip_names)
        if missing:
            preview = ", ".join(missing[:10])
            suffix = "..." if len(missing) > 10 else ""
            raise ValueError(
                f"Evaluation subset file references {len(missing)} clip(s) absent from ground truth: "
                f"{preview}{suffix}"
            )
        selected_pairs = [
            (gt_row, sub_row)
            for gt_row, sub_row in zip(gt_rows, sub_rows)
            if str(gt_row.get("clip_name", "")).strip() in subset_clip_names
        ]
        subset_source = str(subset_file)
    elif use_flag_subset:
        selected_pairs = [
            (gt_row, sub_row)
            for gt_row, sub_row in zip(gt_rows, sub_rows)
            if _truthy_subset_value(gt_row.get(EVAL_SUBSET_FIELD))
        ]
        subset_source = f"ground truth field '{EVAL_SUBSET_FIELD}'"
    selected_count = len(selected_pairs)
    if selected_count != expected_count:
        raise ValueError(
            f"Evaluation subset must select exactly 50% of rows: expected {expected_count} of {total_count}, "
            f"got {selected_count} from {subset_source}."
        )
    selected_gt = [gt_row for gt_row, _ in selected_pairs]
    selected_sub = [sub_row for _, sub_row in selected_pairs]
    print(f"  Evaluation subset: {selected_count}/{total_count} rows ({subset_source})")
    return selected_gt, selected_sub, {
        "enabled": True,
        "source": subset_source,
        "selected_count": selected_count,
        "total_count": total_count,
    }


def _warn_on_nonstandard_clip_names(rows: list[dict], label: str) -> None:
    clip_names = sorted(
        {
            str(row.get("clip_name", "")).strip()
            for row in rows
            if str(row.get("clip_name", "")).strip()
            and not CLIP_NAME_PATTERN.fullmatch(str(row.get("clip_name", "")).strip())
        }
    )
    if not clip_names:
        return
    preview = ", ".join(clip_names[:5])
    suffix = "..." if len(clip_names) > 5 else ""
    print(
        f"⚠  Warning: {label} contains {len(clip_names)} clip_name values "
        f"that do not match XXX_XXX.mp4: {preview}{suffix}",
        file=sys.stderr,
    )


def _normalize_violations(data: list[dict]) -> list[dict]:
    """
    Normalize supported annotation JSON structures into a flat list of rows.

    Supported formats:
    - New flat export: [{clip_name, answer_violation_type, ...}, ...]
    - Legacy grouped export: [{video_id, violations: [{...}, ...]}, ...]
    """
    violations = []
    if not isinstance(data, list):
        raise ValueError("Annotation JSON must be a list.")

    for item in data:
        if not isinstance(item, dict):
            raise ValueError("Annotation JSON entries must be objects.")

        if "violations" in item:
            if not isinstance(item.get("violations"), list):
                raise ValueError("Legacy grouped entries must contain a list under 'violations'.")
            for violation in item.get("violations", []):
                if not isinstance(violation, dict):
                    raise ValueError("Violation entries must be objects.")
                violations.append(dict(violation))
        else:
            violations.append(dict(item))

    return violations


def _has_unique_clip_names(rows: list[dict]) -> bool:
    clip_names = [str(row.get("clip_name", "")).strip() for row in rows]
    return bool(clip_names) and all(clip_names) and len(set(clip_names)) == len(clip_names)


def _align_by_clip_name(gt_rows: list[dict], sub_rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Align rows by clip_name when both files provide unique clip names.
    Reject incomplete submissions instead of scoring only their matching subset.
    Falls back to the existing order-based behavior otherwise.
    """
    if not (_has_unique_clip_names(gt_rows) and _has_unique_clip_names(sub_rows)):
        return gt_rows, sub_rows

    sub_by_clip = {str(row["clip_name"]).strip(): row for row in sub_rows}
    aligned_gt = []
    aligned_sub = []
    missing = []
    for gt_row in gt_rows:
        clip_name = str(gt_row["clip_name"]).strip()
        sub_row = sub_by_clip.get(clip_name)
        if sub_row is None:
            missing.append(clip_name)
            continue
        aligned_gt.append(gt_row)
        aligned_sub.append(sub_row)

    if missing:
        preview = ", ".join(missing[:10])
        suffix = "..." if len(missing) > 10 else ""
        raise ValueError(
            f"Incomplete submission: missing {len(missing)} ground-truth clip(s): "
            f"{preview}{suffix}"
        )

    extra = sorted(set(sub_by_clip) - {str(row["clip_name"]).strip() for row in gt_rows})
    if extra:
        preview = ", ".join(extra[:10])
        suffix = "..." if len(extra) > 10 else ""
        print(
            f"⚠  Warning: ignoring {len(extra)} extra submission clip(s): "
            f"{preview}{suffix}",
            file=sys.stderr,
        )
    return aligned_gt, aligned_sub


def _time_to_seconds(t: str) -> Optional[float]:
    """Convert a valid HH:MM:SS time string to total seconds."""
    try:
        parts = str(t).strip().split(":")
        if len(parts) != 3:
            return None
        h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
    except (TypeError, ValueError):
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= s < 60):
        return None
    return h * 3600 + m * 60 + s


def _normalize_date(value: str) -> Optional[str]:
    """Return a valid YYYY-MM-DD date string, or None for malformed dates."""
    text = str(value or "").strip()
    if not DATE_PATTERN.fullmatch(text):
        return None
    year, month, day = (int(part) for part in text.split("-"))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def _detect_fields(first_violation: dict) -> Tuple[List[str], Optional[str], Optional[str], Optional[str]]:
    """
    From the first violation entry, determine which fields are categorical,
    which description field is present, which date field is present,
    and which time field is present.
    Returns (categorical_fields, description_field, date_field, time_field).
    """
    categorical = []
    description_field = None
    date_field = None
    time_field = None
    for key in first_violation:
        if key in SKIP_FIELDS or key.startswith("question_"):
            continue
        if key in DESCRIPTION_FIELDS and description_field is None:
            description_field = key
        elif key in DATE_FIELDS and date_field is None:
            date_field = key
        elif key in TIME_FIELDS and time_field is None:
            time_field = key
        else:
            categorical.append(key)
    return categorical, description_field, date_field, time_field
# ---------------------------------------------------------------------------
# Main evaluation
# ---------------------------------------------------------------------------
def evaluate(
    groundtruth_path: str,
    submission_path: str,
    bert_idf: bool = True,
    eval_subset: bool = False,
    eval_subset_file: Optional[str] = None,
) -> dict:
    gt_data = _load_json(groundtruth_path)
    sub_data = _load_json(submission_path)
    gt_violations = _normalize_violations(gt_data)
    sub_violations = _normalize_violations(sub_data)
    _warn_on_nonstandard_clip_names(gt_violations, "ground truth")
    _warn_on_nonstandard_clip_names(sub_violations, "submission")
    gt_violations, sub_violations = _align_by_clip_name(gt_violations, sub_violations)
    if len(gt_violations) != len(sub_violations):
        if len(sub_violations) < len(gt_violations):
            raise ValueError(
                f"Incomplete submission: ground truth has {len(gt_violations)} violation row(s) "
                f"but submission has {len(sub_violations)}."
            )
        raise ValueError(
            f"Submission row count mismatch: ground truth has {len(gt_violations)} violation row(s) "
            f"but submission has {len(sub_violations)}."
        )
    if not gt_violations:
        raise ValueError("No comparable annotation rows found.")
    gt_violations, sub_violations, subset_metadata = _filter_eval_subset(
        gt_violations,
        sub_violations,
        eval_subset_file,
        eval_subset,
    )
    # Determine evaluable fields from the FIRST ground-truth entry
    categorical_fields, description_field, date_field, time_field = _detect_fields(gt_violations[0])
    scores: dict[str, float] = {}
    errors: list[str] = []
    # --- Categorical fields: macro F1 ---
    for field in categorical_fields:
        gt_values = [str(v.get(field, "")).strip().lower() for v in gt_violations]
        sub_values = [str(v.get(field, "")).strip().lower() for v in sub_violations]
        # Build a unified label set for consistent encoding
        all_labels = sorted(set(gt_values) | set(sub_values))
        label_to_idx = {l: i for i, l in enumerate(all_labels)}
        gt_encoded = [label_to_idx[v] for v in gt_values]
        sub_encoded = [label_to_idx[v] for v in sub_values]
        f1 = f1_score(gt_encoded, sub_encoded, average="macro", zero_division=0)
        scores[field] = float(f1)
        print(f"  {field:30s}  macro-F1 = {f1:.4f}")

    # --- Date field: exact row-level accuracy ---
    if date_field:
        date_matches = []
        for idx, (gt_v, sub_v) in enumerate(zip(gt_violations, sub_violations), start=1):
            gt_raw = gt_v.get(date_field, "")
            sub_raw = sub_v.get(date_field, "")
            gt_date = _normalize_date(gt_raw)
            sub_date = _normalize_date(sub_raw)
            if gt_date is not None and sub_date is not None:
                date_matches.append(1.0 if gt_date == sub_date else 0.0)
            else:
                date_matches.append(0.0)
                clip_name = str(gt_v.get("clip_name") or sub_v.get("clip_name") or f"row {idx}")
                invalid_parts = []
                if gt_date is None:
                    invalid_parts.append(f"ground truth {date_field}={gt_raw!r}")
                if sub_date is None:
                    invalid_parts.append(f"submission {date_field}={sub_raw!r}")
                errors.append(
                    f"Invalid date value for {clip_name}: "
                    f"{', '.join(invalid_parts)}. Scored as incorrect."
                )
        date_score = float(np.mean(date_matches)) if date_matches else 0.0
        scores[date_field] = date_score
        print(f"  {f'{date_field} accuracy':30s}  score = {date_score:.4f}")

    # --- Time field: ±7 second tolerance ---
    if time_field:
        time_matches = []
        for idx, (gt_v, sub_v) in enumerate(zip(gt_violations, sub_violations), start=1):
            gt_raw = gt_v.get(time_field, "")
            sub_raw = sub_v.get(time_field, "")
            gt_seconds = _time_to_seconds(gt_raw)
            sub_seconds = _time_to_seconds(sub_raw)
            if gt_seconds is not None and sub_seconds is not None:
                diff = abs(gt_seconds - sub_seconds)
                time_matches.append(1.0 if diff <= TIME_TOLERANCE_SEC else 0.0)
            else:
                time_matches.append(0.0)
                clip_name = str(gt_v.get("clip_name") or sub_v.get("clip_name") or f"row {idx}")
                invalid_parts = []
                if gt_seconds is None:
                    invalid_parts.append(f"ground truth {time_field}={gt_raw!r}")
                if sub_seconds is None:
                    invalid_parts.append(f"submission {time_field}={sub_raw!r}")
                errors.append(
                    f"Invalid time value for {clip_name}: "
                    f"{', '.join(invalid_parts)}. Scored as incorrect."
                )
        time_score = float(np.mean(time_matches)) if time_matches else 0.0
        scores[time_field] = time_score
        print(f"  {f'{time_field} (±7s tolerance)':30s}  score = {time_score:.4f}")
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
    # --- Description field: avg(CIDEr_norm, BERTScore) ---
    if description_field:
        gt_descs = [str(v.get(description_field, "") or "") for v in gt_violations]
        sub_descs = [str(v.get(description_field, "") or "") for v in sub_violations]
        # Keep empty pairs in the mean. CIDEr and BERTScore both score empty
        # candidate/reference strings as 0, so blank submissions are penalized.
        if gt_descs and sub_descs:
            # CIDEr (normalised)
            cider_val = cider_norm(sub_descs, gt_descs)
            # BERTScore (F1). IDF weighting is enabled by default to reduce
            # credit from common words; use --no-idf for the legacy behavior.
            (P, R, F1_bert), hash_val = bert_score_fn(
                sub_descs,
                gt_descs,
                model_type="microsoft/deberta-xlarge-mnli",
                lang="en",
                verbose=False,
                return_hash=True,
                idf=bert_idf,
            )
            print("The model's hash is: " + hash_val + "\n")
            bert_val = float(F1_bert.mean())
            desc_score = (cider_val + bert_val) / 2.0
        else:
            cider_val = 0.0
            bert_val = 0.0
            desc_score = 0.0
        scores[description_field] = desc_score
        bert_label = "BERTScore_IDF" if bert_idf else "BERTScore"
        print(f"  {description_field:30s}  CIDEr_norm={cider_val:.4f}  {bert_label}={bert_val:.4f}  avg={desc_score:.4f}")
    # --- Final score: avg(mean_categorical, description) ---
    # Include date, time, and all other categorical fields in the categorical mean
    all_cat_fields = categorical_fields + ([date_field] if date_field else []) + ([time_field] if time_field else [])
    cat_scores = [scores[f] for f in all_cat_fields if f in scores]
    cat_mean = float(np.mean(cat_scores)) if cat_scores else 0.0
    print(f"\n  {'Categorical Mean':30s}  {cat_mean:.4f}")
    if description_field and description_field in scores:
        final_score = (cat_mean + scores[description_field]) / 2.0
    else:
        final_score = cat_mean
    print(f"\n{'='*60}")
    print(f"  Final Score: {final_score:.4f}")
    print(f"{'='*60}")
    results = {
        "field_scores": scores,
        "categorical_mean": cat_mean,
        "final_score": final_score,
        "evaluation_subset": subset_metadata,
    }
    if errors:
        results["errors"] = errors
    return results
# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Evaluate a traffic-violation submission against ground truth."
    )
    parser.add_argument(
        "submission",
        type=str,
        help="Path to the submission JSON file.",
    )
    parser.add_argument(
        "--gt",
        type=str,
        default=str(
            Path(__file__).resolve().parent / "groundtruth.json"
        ),
        help="Path to the ground-truth JSON file (default: groundtruth.json).",
    )
    parser.add_argument(
        "--no-idf",
        action="store_true",
        help="Disable IDF weighting for BERTScore and use the legacy no-IDF behavior.",
    )
    parser.add_argument(
        "--eval-subset",
        action="store_true",
        help=(
            "Score only the 50% evaluation subset marked by the ground-truth "
            "is_eval_subset field, while still requiring a complete submission."
        ),
    )
    parser.add_argument(
        "--eval-subset-file",
        type=str,
        default=None,
        help=(
            "Score only the 50% evaluation subset listed in this manifest. "
            "The file may be a JSON list or an object with a clip_names list."
        ),
    )
    args = parser.parse_args()
    try:
        results = evaluate(
            args.gt,
            args.submission,
            bert_idf=not args.no_idf,
            eval_subset=args.eval_subset,
            eval_subset_file=args.eval_subset_file,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
    # Optionally dump results to a JSON file
    out_path = Path(args.submission).with_suffix(".results.json")
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nDetailed results saved to {out_path}")
    if results.get("errors"):
        print(
            f"\nEvaluation completed with {len(results['errors'])} error(s).",
            file=sys.stderr,
        )
        raise SystemExit(1)
if __name__ == "__main__":
    main()
