# متریک‌های کیفیت داده — DQT (فارسی)

> **این سند توصیفی است، نه هنجاری.** سلسله‌مراتب source-of-truth در
> [`00-START-HERE.md`](00-START-HERE.md) §1 را ببینید: درخت کد بالاتر از هر سند است.
> نسخه‌ی هنجاری واژگی، [`CONVENTIONS-DQT.md`](CONVENTIONS-DQT.md) §0.1 است.
>
> **همه‌ی فرمول‌ها و پیش‌فرض‌های زیر از کد استخراج شده‌اند** و با اجرا کردن واقعی
> pipeline روی یک دیتابیس SQLite verify شده‌اند، نه از روی خواندنِ تنها. شماره‌ی خط
> منابع تا 2026-12-13 درست بود؛ اگر کد حرکت کرد، اول خط را چک کنید نه عدد را.

---

## ۰. دو قاعده‌ای که کل این سند را نگه می‌دارند

### قاعده‌ی اول: چیزی که اندازه‌گیری نشده، «صفرِ خوب» نمی‌گیرد

بُعدی که شرطش برنیآد **هیچ متریکری publish نمی‌کند** — نه `1.0`.

وگرنه یک run بی‌تنظیم «شش بُعدِ سبز» نشان می‌دهد. این همان *false clean bill of
health* است که کل این پروژه بر علیه آن ساخته شده: گزارش پاک برای_checks‌ای که
هرگز اجرا نشدند، بدتر از نبودِ گزارش است، چون اعتماد می‌سازد.

`CONVENTIONS-DQT.md` §0.1 این را برای `timeliness` صریح نوشته:

> *«If none is configured for a table, the dimension MUST be skipped — no metric
> emitted. It MUST NOT be scored 1.0 by default. A dimension nobody measured is
> not a dimension everybody passed.»*

### قاعده‌ی دوم: «چقدر داده هست» از «چقدر داده خوب است» جداست

فیلد `metric_name` اندازه‌گیری را حمل می‌کند و فیلد `dimension` قضاوت را.
`DQMetric.__post_init__` **دقیقاً یکی** از این دو را الزامی می‌کند.

قبلاً قاطی بودند (`NEW-A`) و نتیجه‌اش این بود که **هر grouping یا scoring بر اساس
بُعد غلط بود** — چون `metrics.py` و `profiling.py` نام متریک می‌نوشتند در همان
فیلدی که `diagnostics.py` و `rules.py` قضاوت می‌نوشتند.

---

## ۱. ابعاد شش‌گانه

`DQDimension` یک `Literal` **بسته** است (`src/dqt/common/models.py:40-47`) و در
storage با `CHECK` قفل شده (`src/dqt/common/storage.py`). مجموعه بسته است:
**اضافه کردن بُعد هفتم یعنی اول ویرایش `CONVENTIONS-DQT.md` §0.1**، و بعد کد.

| # | شناسه | فرمول امتیاز | سطح | `value` یعنی چه | پیش‌فرض | منبع |
|---|---|---|---|---|---|---|
| ۱ | `completeness` | `1.0 - (null_count / row_count)`؛ اگر `row_count == 0` → `1.0` | ستون | تعداد NULL | **همیشه** | `profiling.py:284-297` |
| ۲ | `uniqueness` | `distinct_count / present`؛ اگر `present == 0` → `1.0`؛ در `min(score, 1.0)` | ستون | تعداد تکراری | اگر `distinct_count` هست و تقریبی نیست | `profiling.py:415-433` |
| ۳ | `consistency` | `normalized_distinct_count / distinct_count`؛ اگر `distinct_count == 0` → `1.0`؛ سقف `1.0` | ستون | تعداد spelling ناسازگار | اگر هر دو شمارش موجود باشد | `profiling.py:435-454` |
| ۴ | `referential_integrity` | `1.0 if orphans == 0 else 0.0` — **دودویی** | **جدول** | تعداد ردیف یتیم | اگر FK کشف شده باشد | `pipeline.py:713` |
| ۵ | `timeliness` | `0.0 if age_days > max_age_days else 1.0` — **دودویی** | ستون | `age_days` | اگر `TimelinessConfig` داده شده باشد | `pipeline.py:859-888` |
| ۶ | `validity` | `matched_count / considered_count` | ستون | تعداد نامنطبق | فقط از طریق rule یا classification | `pipeline.py:775-796` |

### ۱.۱ `completeness` — چرا مخرج `row_count` است نه `present`

«نبود» را باید نسبت به **کل** سنجید، نه نسبت به چیزهایی که هست. اگر مخرج
`present` بود، ستونی که نیمی NULL دارد هیچ‌وقت زیر ۰٫۵ نمی‌رفت — یعنی مشکل را
پنهان می‌کرد.

جدول خالی → `1.0` و نه تقسیم بر صفر: جدولی که هیچ ردیفی ندارد **بی‌گناه** است،
خراب نه.

### ۱.۲ `uniqueness` — چرا مخرج عمداً غیر-NULL است

`present = row_count - null_count`.

NULLها از هم برابر **نیستند**. اگر مخرج `row_count` بود، شمردنشان یک ستون را
**به‌خاطر Having NULL دوباره «بد» نشان می‌داد** و همان مشکل completeness را زیر
بُعدی دوم گزارش می‌کرد — یعنی **یک نقص، دو بار جریمه**. این دقیقاً خطایی است که
`CONVENTIONS-DQT-data-model.md` §1 (aggregation contract) از آن پرهیز می‌کند.

### ۱.۳ `consistency` — تنها چیزی که شمارش distinct نمی‌بیند

`"Tehran"` و `"tehran"` واقعاً **متمایز**‌اند. پس `distinct_count` هیچ‌کدام را
تکرار حساب نمی‌کند و `uniqueness` آن‌ها را پاک رد می‌کند — ولی نوشته‌شدنشان یک
شکل نیست.

بدون این متریک، ناسازگاری املایی **نامرئی** می‌ماند. این تنها dwarی است که
`normalized_distinct_count` را لازم می‌کند.

### ۱.۴ `referential_integrity` — چرا دودویی و چرا در سطح جدول

دو دلیل:

1. این خاصیت یک **رابطه** است نه یک ستون. پس ستونی برای میانگین‌گیری وجود ندارد.
2. «۰٫۷ صحت ارجاعی» بی‌معناست — یا ردیف یتیم هست یا نیست.

به همین دلیل `roll_up_dimension_scores` **عمداً دستش نمی‌زند**
(`metrics.py:116-118, 126-127`). اختراع کردن یک امتیاز دوم برای همان
`(table, dimension)` باعث می‌شد جواب به این وابسته شود که خواننده کدام ردیف را
انتخاب کرده.

### ۱.۵ `timeliness` — چرا اندازه‌ی خام جداگانه هم publish می‌شود

`max_age_days` **همیشه** قبل از مقایسه با آستانه emit می‌شود
(`pipeline.py:860-871`)، و امتیاز دودویی فقط وقتی که آستانه وجود دارد
(`pipeline.py:877-888`).

یعنی «چقدر قدیمی است» از «آیا قبول است» **جدا** است. اگر آستانه ست نشده باشد،
عدد خام تنها چیزی است که می‌ماند — و دقیقاً به همین دلیل باید باشد: DBA می‌تواند
ببیند داده چقدر قدیمی است حتی وقتی DQT هنوز نمی‌داند آستانه‌اش چیست.

### ۱.۶ `validity` — چرا ممکن است هیچ متریکری ندهد

اگر `semantic_type == "unknown"` یا `considered_count == 0` باشد، **هیچ متریکری
emit نمی‌شود** (`pipeline.py:776-777`). همان اصل قاعده‌ی اول.

استنتاج نوع بر روی **نمونه** انجام می‌شود (`sample_size`)، پس `considered_count`
می‌گوید قضاوت روی چه چیزی شده — و اگر صفر باشد، قضاوتی وجود ندارد.

---

## ۲. متریک‌های سطح run (`dimension = None`)

اینها **اندازه‌گیری**‌اند نه قضاوت — به همین `dimension` ندارند. **پنج نام دقیق**
و هیچ نام ششمی در کل کد نیست:

| `metric_name` | چرا لازم است | منبع |
|---|---|---|
| `table_count` | بدون دانستن «چیز را روی چه چیزی اندازه گرفتید»، هیچ امتیازی تفسیرپذیر نیست. مخرج trend هم همین است | `metrics.py:49-55` |
| `column_count` | همان، در مقیاس ستون | `metrics.py:56-62` |
| `row_count` | per-table. یک امتیاز completeness روی ۳ ردیف و روی ۳ میلیون ردیف یکی读 می‌شود ولی یکی نیست | `profiling.py` |
| `average_completeness` | تصویر سریع کل پایگاه — ولی با یک تصمیم طراحی که پایین توضیح داده شده | `metrics.py:63-69` |
| `max_age_days` | قدیمی‌ترین timestamp هر جدول، خام و قبل از هر قضاوت | `pipeline.py:860-871` |

### چرا `average_completeness` میانگینِ ستون‌هاست نه میانگینِ میانگینِ جدول‌ها

اینها وقتی جدول‌ها **عرض متفاوت** دارند فرق می‌کنند. دلیل انتخاب دو چیز دارد
(`metrics.py:84-89`):

1. میانگینِ ستون چیزی است که `RunStore.average_score_by_dimension` **همیشه**
   برگردانده — پس هر chart‌ای که کشیده شده سر جای خودش می‌ماند.
2. میانگینِ میانگینِ جدول یک lookup table **تک‌ستونی** را **هم‌وزن** یک fact table
   **چهل‌ستونی** می‌کرد.

---

## ۳. آمار خام ستون (`ColumnProfile`)

۱۲ فیلد (`profiling.py:84-95`)، همه در **یک aggregate query per table** — قانون
«profiling is single-pass» در `AGENTS.md`: یک DBA این را روی جدول production
می‌گیرد، پس *one-query-per-statistic-per-column* ممکن نیست.

| فیلد | چرا هست |
|---|---|
| `null_count`, `row_count` | صورت و مخرج completeness |
| `data_type` | از **کاتالوگ**، نه استنتاج — تا مبنای قضاوت معلوم باشد |
| `min_value`, `max_value` | ورودی‌های validity و timeliness |
| `mean_value` | برای تشخیص انحراف |
| `distinct_count` | مخرج uniqueness |
| `normalized_distinct_count` | مخرج consistency — **بدون این، `"Tehran"`/`"tehran"` دیده نمی‌شود** |
| `distinct_is_approximate` | **پرچم صداقت.** اگر شمارش تقریبی باشد، uniqueness از آن ساخته نمی‌شود و متریک کلاً skip می‌شود |

`distinct_is_approximate` جهت امنِ خطا را نشانه می‌گیرد: **بهتر است متریکری نباشد
تا یک عدد تقریبی که قاطع به نظر برسد.** یک DBA که بر اساس عدد تقریبی تصمیم
می‌گیرد، بدتر از DBA‌ای است که می‌داند داده ندارد.

---

## ۴. Roll-up — دو scope

| `metadata.scope` | چرا |
|---|---|
| `"table"` | امتیاز جدول = میانگین ستون‌هایش. بدون آن، دیدن «**کدام** جدول مشکل دارد» ممکن نبود |
| `"run"` | تصویر کلی — میانگین روی ستون‌ها، نه روی جدول‌ها (دلیلش در §۲) |
| `rolled_up_from` | تعداد ستون‌هایی که میانگین از آنها گرفته شده |

`rolled_up_from` ضروری است چون **بدون آن، یک roll-up جدول از یک امتیاز ستون
قابل تمایز نیست** — هر دو `dimension`، یک نام جدول و یک `score` دارند — و هر
مصرف‌کننده مجبور بود این تمایز را از «ندادنِ نام ستون» بازسازی کند
(`metrics.py:73-78`).

---

## ۵. عبارت‌های rule — چهارده عبارت، مجموعه‌ی بسته

ناشناخته → **اجرا نمی‌شود** و یک `DQIssue` با severity خطا می‌گیرد
(`rules.py:2793-2806`، بلوک `decode_unknown`).

| سطح | عبارت‌ها |
|---|---|
| ستون (۵) | `NOT NULL` · `UNIQUE` · `RANGE` · `REGEX` · `REFERENCE` |
| جدول (۷) | `UNIQUE_TOGETHER` · `FOREIGN_KEY` · `CONDITIONAL_NOT_NULL` · `FRESHNESS` (جدیدترین timestamp در برابر `max_age`+`unit`؛ جدول خالی یک **یافته** است نه خطا) · `ROW_COUNT` (بازهٔ مطلق `min`/`max`؛ نبودِ هر دو bound رد می‌شود) · `SCHEMA_MATCH` (مقایسهٔ metadata کشف‌شدهٔ دو جدول — بدون هیچ query) · `DATE_GAP` (افزودهٔ 2026-12-15، parity 1.3b: روزهای کاری غایب از پوششِ بین MIN و MAX ستون تاریخ؛ `exclude_weekends`/`exclude_dates` روزها را از شمارش حذف می‌کنند؛ جدول خالی یافته است) |
| بین‌جدولی (۲) | `ROW_COUNT_MATCH` · `AGGREGATE_MATCH` — مقایسه با `reference_table` و با `tolerance`/`tolerance_percent` صریح؛ بدون آن‌ها مقایسه **دقیق** است |

`DATE_GAP` لند شد (2026-12-15، parity 1.3b) با معنای settled که پیش از
نوشتنِ هر SQL ثبت و تأیید شد: gap یعنی **روز کاری غایب** در بازهٔ
فراگیر [MIN, MAX] — نه gap تقویمی — پس جدولی که فقط روزهای کاری را دارد
هیاهوی آخر هفته نمی‌گیرد. `exclude_weekends` و `exclude_dates` (فهرست
ISO-8601 سخت‌گیرانه، محدود به ۳۶۶ ورودی، ارقام ASCII — تاریخ با ارقام
فارسی به نام رد می‌شود، نه خطای خاموش) روزها را از شمارش حذف می‌کنند.
مجموعهٔ روزها با **یک statement محدود** fetch می‌شود (قابلیت جدید
`bounded_distinct_select_sql` — در T-SQL از نوع `SELECT DISTINCT TOP (n)`)
چون جبرِ exclusion باید بداند کدام روزهای حذف‌شده row هم دارند؛ شمارشِ
فقط، همان «جواب محتمل-ولی-متفاوت» را برای جدولِ آخر-هفته-دار گزارش
می‌کرد. walk روی سقف ۳۶٬۶۰۰ روز (۱۰۰ سال) محدود است و بیش از آن به نام
رد می‌شود. گیت تایپ per-dialect است (`supports_date_gap`): PostgreSQL و
SQL Server فقط `date` واقعی را walk می‌کنند — timestamp به نام رد می‌شود،
نه truncate بی‌صدا؛ SQLite گیت FRESHNESS را دارد (متن ISO قرارداد این
ریپو است) و روزِ یک literal شبیه-timestamp، روز تقویمیِ همان stored است،
هرگز جابه‌جا با timezone. جدول خالی یا همگی-NULL یافته است نه crash؛
مخرجِ درصدِ آستانه را روزهای کاریِ بازه دارند — برخلاف بقیهٔ چک‌های
شمارش‌محور سطح-جدول که درصد را به نام رد می‌کنند.

** نردبان آستانهٔ دو‌سطحی (افزودهٔ 2026-12-14، parity 1.5a):** ruleهای
شمارش‌محور می‌توانند `thresholds` داشته باشند — `warn_at`/`fail_at`
(شمارش) یا `warn_percent_at`/`fail_percent_at` (درصد از جمعیتی که check
ارزیابی می‌کند). صفر نقض همیشه pass است؛ کرانهها inclusive؛ رسیدن به
کرانهٔ خطا با severity خود rule گزارش می‌شود، رسیدن فقط به warn با
`"warning"`. گیت `--fail-on error` لایهٔ warn را نادیده می‌گیرد.
`enabled: false` rule را قبل از هر scan رد می‌کند — ولی summary همچنان
نامش را با صفر target نشان می‌دهد (سکوت = تکرار NEW-Q).

**فیلتر سطری (افزودهٔ 2026-12-14، parity 1.5b):** `filter: {column, op,
value}` با مجموعهٔ بستهٔ اپراتورها — ruleهای شمارش‌محور ستونی (NOT NULL /
UNIQUE / RANGE / REGEX در v1) می‌توانند خودشان را به زیرمجموعه‌ای از سطرها
محدود کنند؛ aggregateها داخل derived table فیلترشده اجرا می‌شوند (precedent
همان reconciliation): rule فیلترشده scan خودش را می‌پردازد، فیلترهای
یکسان share می‌کنند، زیرمجموعهٔ خالی یک verdict است نه خطا، و درصد
thresholdها از جمعیت فیلترشده‌اند. جای دیگر **با نام رد می‌شود** نه بی‌صدا.

**نمونهٔ ردیف‌های ناموفق (افزودهٔ 2026-12-14، parity 1.6b):**
`params.sample_rows: true` — وقتی check ناموفق شود، تا پنج ردیف از
زیرمجموعهٔ ناقض در `evidence["sample_rows"]` (یک read کران‌دار از
`limited_select_sql` خود dialect) به store، خروجی JSON، بخش issues گزارش
HTML و بلوک‌های sample گزارش PDF می‌رود — بدون آنکه مصرف‌کننده‌ای بداند
sample چیست. opt-in per rule (رشد evidence تصمیم نویسندهٔ rule است نه
default)، کران‌دار (صفحهٔ دلخواه، بدون ترتیب)، و **matching** (predicate
نمونه آینهٔ aggregate است: subset فیلترشده، و NULLهای RANGE هم exclude
می‌شوند). مجموعه در 1.6c گسترش یافت: NOT NULL / RANGE /
CONDITIONAL_NOT_NULL به‌علاوهٔ UNIQUE / REFERENCE / REGEX — پنجرهٔ UNIQUE
دقیقاً ردیف‌های «اضافیِ» شمارش را نگه می‌دارد، REFERENCE از شرط خود
fragment نمونه می‌گیرد و REGEX از predicate خود dialect؛ عبارت‌های
table-level با نام رد می‌شوند. خطای sample query خود check را fail
می‌کند — verdict دوم بی‌صدا وجود ندارد.

| تصمیم | دلیل |
|---|---|
| مجموعه‌ی بسته به جای پذیرش SQL آزاد | **یعنی این field هیچ سطح SQL injection ندارد** — که یک property امنیتی *قوی‌تر* از پذیرش SQL آزاد است. یک rule file با privilegeهای دیتابیس اجرا می‌شود، پس باید مثل trusted code رفتار کرد |
| `targets_error` جدا از `targets_failed` | **rule ای که اجرا نشد نباید «پاک» حساب شود.** این تفکیک، false clean bill of health را مسدود می‌کند |
| `REGEX` روی SQL Server از خودِ سرور پیروی می‌کند نه شمارهٔ نسخه — اگر سرور نتواند، رد می‌شود نه بی‌صدا pass | یک پروب بی‌ضرر، ‏`REGEXP_LIKE` را در همان شکلِ دقیقِ predicate تأیید می‌کند (جفت منطبق → truthy، نامنطبق → falsy) — سرور توانا regex بومی می‌گیرد و سرور ناتوان (اندازه‌گیری‌شده روی 2019 مالک و 2022 ‏CI — خطای 195) ردّ نامدار. گزارش نتیجه‌ی جعلی بدتر از گفتنِ «نمی‌توانم» است |

`RuleRunResult` پنج فیلد دارد: `run_id`, `rule_name`, `targets_checked`,
`targets_failed`, `targets_error`.

---

## ۶. پیش‌فرض‌های پیکربندی و دلیل هرکدام

| کلاس | پیش‌فرض | دلیل |
|---|---|---|
| `ProfilingConfig` | `distinct_counts=True`, `approximate_distinct=False` | تقریبی کردن یک تصمیم آگاهانه است، نه پیش‌فرض — چون مستقیماً روی uniqueness اثر می‌گذارد |
| `ClassificationConfig` | `enabled=False`, `sample_size=1000`, `minimum_match_ratio=0.8`, `persian_normalization=False` | **تنها مرحله‌ای است که مقادیر واقعی را می‌خواند.** اجرا دوباره‌اش یعنی دو برابر شدن گران‌ترین مرحله‌ی pipeline |
| `MissingnessConfig` | `enabled=False`, `top_patterns=5` | «یک اسکن دوم روی جدول production یک تصمیم است، نه یک پیش‌فرض» — profiling خودش یک اسکن عمدی کامل است |
| `TimelinessConfig` | `max_age_days` الزامی، **بدون flag `enabled`** | تنظیمش یعنی فعالش. یک flag `enabled` جدا می‌توانست به «فعال ولی بدون آستانه» برسد، یعنی **قضاوت بدون معیار** |
| `MonitoringConfig` | `max_score_drop` الزامی | آستانه‌ی drift. `drift_issues` فقط **افت** را گزارش می‌کند تا یک جدول سالم درباره‌ی بهبودش noise تولید نکند |
| **همه‌ی کلاس‌ها** | `extra="forbid"` | pydantic به‌طور پیش‌فرض extras را نادیده می‌گیرد؛ `exclude_tabels` یک بار تمیز parse می‌شد و DQT هر-table‌ای را profile می‌کرد که نویسنده می‌خواست رد شود. **هر کلید دیگری به جز `read_only` در جهت «انجام دادنِ بیشتر از درخواست» خطا می‌کرد** — و `read_only` پیش‌فرضش امن است، پس misspelling آن fail-safe است |

---

## ۷. مجموعه‌های بسته‌ی دیگر

| نام | اعضا |
|---|---|
| `IssueSeverity` | `info` · `warning` · `error` · `critical` |
| `RunStatus` | `success` · `partial` · `failed` |
| `ROLLUP_SCOPES` | `"table"` · `"run"` |

هر سه در storage با `CHECK` قفل شده‌اند
(`tests/unit/common/test_storage_constraints.py`).

---

## ۸. شکاف‌های شناخته‌شده

اینها را در کد دیدم، نه از حافظه. هیچ‌کدام «فراموش‌شده» نیست؛ بعضی تصمیم‌اند.

1. ~~**`DQIssue.dimension` در سطح تایپ `str` آزاد است**~~ — **بسته شد**
   (2026-12-15، ‏`NEW-Q`+`NEW-Y`+refine تایپ): تایپ حالا `DQDimension` است
   (`models.py:207`) — گاردِ compile برای mypy؛ rule فایل با dimension خارج
   از مجموعه در همان load رد می‌شود (validator روی `RuleConfig`؛
   ‏`dqt check` با exit 3 و نام فایل)، و `DQIssue` دستیِ خارج از مجموعه در
   `save_run` با `IntegrityError` و rollback کامل رد می‌شود. enforcement
   زمانِ اجرا عمداً به `__post_init__` اضافه نشد — طبق سند data-model، قیدِ
   مقدارِ result در emitting code یا storage CHECK است و هر دو سر حالا
   بلند صدا می‌کنند؛ annotation دیتکلاس در runtime اعمال نمی‌شود و این
   دقیقاً همان چیزی است که تستِ pin آن را ثبت می‌کند.
2. **`validity` بدون rule یا classification صفر متریک دارد** — نه صفرِ خوب، بلکه
   *هیچ*. مطابق قاعده‌ی §۰ درست است، ولی یعنی یک run بی‌تنظیم شش بُعد نشان
   نمی‌دهد، بلکه **چهارتا** را.
3. **`consistency` فقط varian حرف و فرمت را می‌بیند** — `"Tehran"` در برابر
   `"tehran"`. سازگاری معنایی (مثلاً واحد پول مختلف در یک ستون) را نمی‌بیند.
4. **`uniqueness` از `distinct_count` تقریبی ساخته نمی‌شود** — اگر
   `distinct_is_approximate` باشد متریک کلاً skip می‌شود (`profiling.py:415`).
   جهت امنِ خطا.
5. **`run_rule_results` فقط summary هر rule را persist می‌کند**، نه `RuleResult`
   تک‌تک ردیف‌ها. یعنی trend در سطح rule بله، ولی drill-down به ردیف مشخص نه.
6. **ایندکس `(run_id, severity, dimension)` روی `run_issues` ساخته نشده**، در حالی
   که مسیر UI آن را می‌خواند (`ui/api.py:154` → `storage.py:867-873`).

---

## ۹. اگر می‌خواهید متریک جدیدی اضافه کنید

这套 سه قانون را باید رعایت کند:

1. یا در مجموعه‌ی بسته‌ی **شش** بُعد جا بگیرد — و اگر واقعاً بُعد هفتم است، **اول**
   `CONVENTIONS-DQT.md` §0.1 و بعد `DQDimension` و بعد `CHECK`های storage و بعد
   کد. ترتیب Importance ندارد؛ ترتیب * مالکیت* است.
2. یا با `metric_name` به‌عنوان **اندازه‌ی خام** منتشر شود، نه قضاوت.
3. و اگر اندازه‌گیری نشد، **صفر منتشر نکند.**

و یک چیز دیگر: هر عددی کهpublish می‌کنید باید `value` و `metadata` داشته باشد که
بگوید **از کجا آمده**. یک امتیاز بدون مخرج، عددی است که نمی‌توان پرسید «روی چند
ردیف؟».
