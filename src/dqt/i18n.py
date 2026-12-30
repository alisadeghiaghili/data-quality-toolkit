"""The English↔Persian vocabulary DQT renders reports and screens in (`VIZ-4`).

`docs/PLAN-VIZ-UI.md` §5: report and screen text are bilingual. **CLI output
and code stay English-only**, which this module does not change.

**A fixed glossary, not a translator.** A dimension name rendered two ways in
one report is a correctness bug rather than a style issue: a reader comparing
two sections cannot tell whether they describe the same dimension. The table
below is closed, and ``tests/unit/test_i18n.py`` proves it complete — so
nothing here needs a runtime fallback, and a missing translation fails a test
instead of quietly shipping an English word into a Persian page.

**Mirror the layout, not the data.** :func:`is_rtl` decides direction in one
place, and :func:`ltr_span` keeps identifiers, SQL and numbers left-to-right
inside it. ``orders.customer_id`` reordered by a bidirectional algorithm is
not a translation of anything — it is a different table name, and printing
one is worse than printing the English.

Charts do not mirror at all. A bar chart is a measurement, and reflecting it
would put the largest value where a Persian reader's eye starts while the
axis still said otherwise.

Example:
    from dqt.i18n import translate

    heading = translate("completeness", "fa")
"""

from __future__ import annotations

import html
from typing import Literal

__all__ = [
    "LANGUAGES",
    "TRANSLATIONS",
    "Language",
    "is_rtl",
    "ltr_span",
    "translate",
]

#: The languages DQT renders. Closed: adding one means adding every row
#: below, which is the point -- a language half-translated is worse than one
#: not offered.
Language = Literal["en", "fa"]

#: The same set, checkable at runtime.
LANGUAGES: tuple[Language, ...] = ("en", "fa")

#: Every word DQT puts on a page, in both languages.
#:
#: English is a row here rather than "the key itself". Treating the key as
#: the English text would make the two languages behave differently, and
#: would ship an internal identifier at a reader the day a key stopped being
#: a real word -- ``referential_integrity`` is exactly that day.
TRANSLATIONS: dict[str, dict[Language, str]] = {
    # Dimensions
    "completeness": {"en": "completeness", "fa": "کامل بودن"},
    "validity": {"en": "validity", "fa": "اعتبار"},
    "uniqueness": {"en": "uniqueness", "fa": "یکتایی"},
    "consistency": {"en": "consistency", "fa": "هم‌خوانی"},
    "referential_integrity": {"en": "referential integrity", "fa": "یکپارچگی ارجاعی"},
    "timeliness": {"en": "timeliness", "fa": "به‌هنگام بودن"},
    # Severities
    "info": {"en": "info", "fa": "اطلاع"},
    "warning": {"en": "warning", "fa": "هشدار"},
    "error": {"en": "error", "fa": "خطا"},
    "critical": {"en": "critical", "fa": "بحرانی"},
    # Run statuses
    "success": {"en": "success", "fa": "موفق"},
    "partial": {"en": "partial", "fa": "ناقص"},
    "failed": {"en": "failed", "fa": "ناموفق"},
    # Screen and report labels
    # Added for the PDF report (`F12`). The HTML report carries its title in
    # the document structure; a PDF has no <title>, so the heading on the
    # page is the only place it can say what it is.
    "report_title": {"en": "Data Quality Report", "fa": "گزارش کیفیت داده"},
    "overview": {"en": "Overview", "fa": "نمای کلی"},
    "run": {"en": "Run", "fa": "اجرا"},
    "runs": {"en": "Runs", "fa": "اجراها"},
    "recent_runs": {"en": "Recent runs", "fa": "اجراهای اخیر"},
    "fleet": {"en": "Fleet", "fa": "ناوگان"},
    "wall": {"en": "Wall", "fa": "دیوار"},
    "stale": {"en": "stale", "fa": "کهنه"},
    "dark_mode": {"en": "Dark mode", "fa": "حالت تاریک"},
    "search": {"en": "Search…", "fa": "جست‌وجو…"},
    "search_results": {"en": "Search results", "fa": "نتایج جست‌وجو"},
    "search_prompt": {
        "en": "Type a table, rule or run name.",
        "fa": "نام جدول، قاعده یا اجرا را بنویسید.",
    },
    "no_matches": {"en": "No matches.", "fa": "مطابقی نیست."},
    "table_dossier": {"en": "Table dossier", "fa": "پروندهٔ جدول"},
    "profiled_runs": {"en": "Runs that profiled it", "fa": "اجراهای این جدول"},
    "latest_columns": {"en": "Latest column statistics", "fa": "آخرین آمار ستون‌ها"},
    "latest_issues": {"en": "Issues in the latest run", "fa": "مسائل آخرین اجرا"},
    "no_table_history": {
        "en": "This table has not been profiled in any stored run.",
        "fa": "این جدول در هیچ اجرایی پروفایل نشده است.",
    },
    "issues_grouped": {"en": "Grouped issues", "fa": "مسائل تجمیع‌شده"},
    "view_grouped": {"en": "Grouped view", "fa": "نمای تجمیع‌شده"},
    "view_list": {"en": "Full list", "fa": "فهرست کامل"},
    "count": {"en": "Count", "fa": "تعداد"},
    "sample": {"en": "Sample", "fa": "نمونه"},
    "compare_runs": {"en": "Compare runs", "fa": "مقایسهٔ اجراها"},
    "compare": {"en": "Compare", "fa": "مقایسه"},
    "delta": {"en": "Delta", "fa": "تغییر"},
    "new_issues": {"en": "New issues", "fa": "مسائل جدید"},
    "resolved_issues": {"en": "Resolved issues", "fa": "مسائل حل‌شده"},
    "changed_issues": {"en": "Changed issues", "fa": "مسائل تغییرکرده"},
    "no_new_issues": {"en": "No new issues.", "fa": "مسائل جدیدی نیست."},
    "no_resolved_issues": {"en": "No resolved issues.", "fa": "مسائل حل‌شده‌ای نیست."},
    "no_changed_issues": {"en": "No changed issues.", "fa": "تغییری در مسائل نیست."},
    "need_two_runs": {
        "en": "At least two runs are needed to compare.",
        "fa": "برای مقایسه حداقل دو اجرا لازم است.",
    },
    "pick_two_runs": {"en": "Pick two runs to compare.", "fa": "دو اجرا برای مقایسه انتخاب کنید."},
    "no_scores": {
        "en": "No run-level scores recorded.",
        "fa": "نمرهٔ سطح اجرا ثبت نشده است.",
    },
    "score": {"en": "Score", "fa": "نمره"},
    "last_run": {"en": "Last run", "fa": "آخرین اجرا"},
    "issues": {"en": "Issues", "fa": "مسائل"},
    "tables": {"en": "Tables", "fa": "جدول‌ها"},
    "schema": {"en": "Schema", "fa": "اسکیما"},
    "table": {"en": "Table", "fa": "جدول"},
    "column": {"en": "Column", "fa": "ستون"},
    "message": {"en": "Message", "fa": "پیام"},
    "severity": {"en": "Severity", "fa": "شدت"},
    "dimension": {"en": "Dimension", "fa": "بُعد"},
    "status": {"en": "Status", "fa": "وضعیت"},
    "connection": {"en": "connection", "fa": "اتصال"},
    "started": {"en": "started", "fa": "شروع"},
    "quality_by_dimension": {"en": "Quality by dimension", "fa": "کیفیت بر حسب بُعد"},
    "issues_by_dimension": {"en": "Issues by dimension", "fa": "مسائل بر حسب بُعد"},
    "issues_by_severity": {"en": "Issues by severity", "fa": "مسائل بر حسب شدت"},
    "not_measured": {"en": "not measured", "fa": "اندازه‌گیری نشده"},
    "no_runs": {"en": "No runs recorded yet.", "fa": "هنوز اجرایی ثبت نشده است."},
    "no_tables": {
        "en": "No tables were profiled in this run.",
        "fa": "در این اجرا جدولی پروفایل نشد.",
    },
    "no_issues": {
        "en": "No issues were found in this run.",
        "fa": "در این اجرا مسئله‌ای یافت نشد.",
    },
    "view_issues": {"en": "View issues", "fa": "مشاهدهٔ مسائل"},
    "stage_errors": {"en": "Stage Errors", "fa": "خطاهای مرحله"},
    # Trends screen
    "trends": {"en": "Trends", "fa": "روندها"},
    "no_trends": {"en": "No trends to show yet.", "fa": "هنوز روندی برای نمایش نیست."},
    # Exclusion visibility (report + UI)
    "excluded_tables": {"en": "Excluded tables", "fa": "جدول‌های مستثنی‌شده"},
    "reason": {"en": "Reason", "fa": "دلیل"},
    # Rules screen (VIZ-6)
    "rules": {"en": "Rules", "fa": "قوانین"},
    "rule": {"en": "Rule", "fa": "قانون"},
    "history": {"en": "History", "fa": "تاریخچه"},
    "targets_checked": {"en": "Checked", "fa": "بررسی‌شده"},
    "targets_failed": {"en": "Failed", "fa": "ناموفق‌ها"},
    "targets_error": {"en": "Errored", "fa": "خطاخورده"},
    "matched_nothing": {
        "en": "These rules matched no table or column. A rule that matches "
        "nothing reports no failures, which reads exactly like a rule that "
        "passes.",
        "fa": "این قوانین به هیچ جدول یا ستونی نخوردند. قانونی که به چیزی "
        "نمی‌خورد هیچ شکستی گزارش نمی‌کند، و این دقیقاً شبیه قانونی است که "
        "پاس شده.",
    },
    "no_rules": {
        "en": "No rules were evaluated in this run.",
        "fa": "در این اجرا قانونی ارزیابی نشد.",
    },
    "no_history": {
        "en": "This rule has not run yet.",
        "fa": "این قانون هنوز اجرا نشده است.",
    },
    # HTML report labels. The report renders in the language it is asked for,
    # so every reader-facing string it prints has a row here. The English
    # rows are the pre-bilingual text verbatim: an ``en`` report is the
    # artifact that existed before this section, unchanged.
    "report_h1": {"en": "DQT Data Quality Report", "fa": "گزارش کیفیت دادهٔ DQT"},
    "document_title": {"en": "DQT Report", "fa": "گزارش DQT"},
    "generated": {"en": "Generated", "fa": "تولیدشده"},
    "run_summary": {"en": "Run Summary", "fa": "خلاصهٔ اجرا"},
    "field": {"en": "Field", "fa": "فیلد"},
    "value": {"en": "Value", "fa": "مقدار"},
    "run_id": {"en": "Run ID", "fa": "شناسهٔ اجرا"},
    "started_label": {"en": "Started", "fa": "آغاز"},
    "ended_label": {"en": "Ended", "fa": "پایان"},
    "duration": {"en": "Duration", "fa": "مدت"},
    "tables_scanned": {"en": "Tables scanned", "fa": "جدول‌های پیمایش‌شده"},
    "total_issues": {"en": "Total issues", "fa": "مجموع مسائل"},
    "total_metrics": {"en": "Total metrics", "fa": "مجموع متریک‌ها"},
    "stage_label": {"en": "Stage", "fa": "مرحله"},
    "stage_error_kind": {"en": "Error", "fa": "نوع خطا"},
    "stage_errors_note": {
        "en": "These stages did not complete. Numbers below are computed from whatever did.",
        "fa": "این مرحله‌ها کامل نشدند. اعداد پایین از آنچه کامل شد محاسبه شده‌اند.",
    },
    "rule_verdicts": {"en": "Rule Verdicts", "fa": "حکم قوانین"},
    "verdict": {"en": "Verdict", "fa": "حکم"},
    "verdict_pass": {"en": "pass", "fa": "پذیرفته"},
    "verdict_fail": {"en": "fail", "fa": "مردود"},
    "targets_label": {"en": "Targets", "fa": "هدف‌ها"},
    "failed_label": {"en": "Failed", "fa": "شکست‌خورده"},
    "errors_label": {"en": "Errors", "fa": "خطاها"},
    "threshold_tiers": {"en": "Threshold tiers", "fa": "سطوح آستانه"},
    "table_summary": {"en": "Table Summary", "fa": "خلاصهٔ جدول‌ها"},
    "rows_label": {"en": "Rows", "fa": "ردیف‌ها"},
    "avg_completeness": {"en": "Avg Completeness", "fa": "کامل بودن میانگین"},
    "column_metrics": {"en": "Column Metrics", "fa": "متریک‌های ستون"},
    "type_label": {"en": "Type", "fa": "نوع"},
    "semantic_label": {"en": "Semantic", "fa": "معنایی"},
    "null_count": {"en": "Null Count", "fa": "تعداد نال"},
    "distinct_label": {"en": "Distinct", "fa": "متمایز"},
    "min_label": {"en": "Min", "fa": "کمینه"},
    "max_label": {"en": "Max", "fa": "بیشینه"},
    "mean_label": {"en": "Mean", "fa": "میانگین"},
    "sample_rows_label": {"en": "Sample rows", "fa": "نمونهٔ ردیف‌ها"},
    "no_issues_detected": {
        "en": "No issues detected.",
        "fa": "هیچ مسئله‌ای تشخیص داده نشد.",
    },
    "missing_data": {
        "en": "Missing Data (sibling package)",
        "fa": "دادهٔ گمشده (بستهٔ هم‌خانواده)",
    },
    "external_analyser_note": {
        "en": "Computed by an external analyser, not by DQT. Figures "
        "describe the sampled rows only.",
        "fa": "محاسبه‌شده توسط تحلیلگر خارجی، نه DQT. اعداد فقط ردیف‌های "
        "نمونه‌برداری‌شده را توصیف می‌کنند.",
    },
    "missing_label": {"en": "Missing", "fa": "مفقود"},
    "missing_percent": {"en": "Missing %", "fa": "درصد مفقود"},
    "rows_sampled": {"en": "Rows sampled", "fa": "ردیف‌های نمونه‌گرفته"},
    "unspecified": {"en": "unspecified", "fa": "نامشخص"},
    "approximate": {"en": "(approximate)", "fa": "(تقریبی)"},
    # Run-to-run diff (parity DQT-12). The compare_runs key above predates
    # this section and names the action; these name the diff report's parts.
    "comparison_summary": {"en": "Comparison summary", "fa": "خلاصهٔ مقایسه"},
    "base_run": {"en": "Base run", "fa": "اجرای پایه"},
    "target_run": {"en": "Target run", "fa": "اجرای هدف"},
    "schema_changes": {"en": "Schema changes", "fa": "تغییرهای طرح"},
    "tables_added": {"en": "Tables added", "fa": "جدول‌های افزوده‌شده"},
    "tables_removed": {"en": "Tables removed", "fa": "جدول‌های حذف‌شده"},
    "columns_added": {"en": "Columns added", "fa": "ستون‌های افزوده‌شده"},
    "columns_removed": {"en": "Columns removed", "fa": "ستون‌های حذف‌شده"},
    "row_count_changes": {"en": "Row count changes", "fa": "تغییر تعداد ردیف‌ها"},
    "column_changes": {"en": "Column changes", "fa": "تغییرات ستون‌ها"},
    "no_changes": {"en": "No changes.", "fa": "تغییری رخ نداده است."},
    # Run-to-run diff and veridist bridge (parity DQT-12 / DQT-15). The
    # distribution-fit labels name the columns of the veridist report block;
    # "converged" renders its cell through the pass/fail verdicts above.
    "distribution_fit": {
        "en": "Distribution fit (sibling package)",
        "fa": "برازش توزیع (بستهٔ هم‌خانواده)",
    },
    "distribution_family": {"en": "Family", "fa": "خانواده"},
    "event_count": {"en": "Events", "fa": "رویدادها"},
    "censored_count": {"en": "Censored", "fa": "سانسور‌شده"},
    "converged": {"en": "Converged", "fa": "همگرا"},
    "fitted_parameters": {"en": "Fitted parameters", "fa": "پارامترهای برازش‌یافته"},
    "null_rows": {"en": "NULL rows", "fa": "ردیف‌های نال"},
}


def translate(key: str, language: Language) -> str:
    """Return *key*'s word in *language*.

    Args:
        key: A key of :data:`TRANSLATIONS`.
        language: One of :data:`LANGUAGES`.

    Returns:
        The translated word.

    Raises:
        KeyError: If *key* is not in the glossary. Falling back to the key
            would print an internal identifier at a reader.
        ValueError: If *language* is not one DQT renders. The set is closed,
            and guessing would pick a language on someone's behalf.

    Example:
        assert translate("error", "en") == "error"
    """
    if language not in LANGUAGES:
        raise ValueError(f"Unknown language {language!r}; DQT renders {', '.join(LANGUAGES)}.")
    if key not in TRANSLATIONS:
        raise KeyError(f"No translation for {key!r}.")
    return TRANSLATIONS[key][language]


def is_rtl(language: Language) -> bool:
    """Report whether *language* reads right to left.

    Decided in one place so a report and a screen cannot disagree about it.

    Args:
        language: One of :data:`LANGUAGES`.

    Returns:
        True for Persian.

    Example:
        assert is_rtl("fa") is True
    """
    return language == "fa"


def ltr_span(value: object) -> str:
    """Wrap *value* so it stays left-to-right inside right-to-left text.

    Identifiers, SQL and numbers are data, not prose. Inside an RTL block a
    browser's bidirectional algorithm reorders bare Latin text, so this is
    what keeps ``orders.customer_id`` readable rather than merely present.

    The value is escaped, because identifiers come from the database like
    everything else.

    Args:
        value: Text or a number to keep in reading order.

    Returns:
        The wrapped, escaped markup.

    Example:
        assert ltr_span("orders") == '<span dir="ltr">orders</span>'
    """
    return f'<span dir="ltr">{html.escape(str(value))}</span>'
