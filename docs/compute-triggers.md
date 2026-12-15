# טבלת טריגרים ופקודות מצב קבועות ב-Imperium (`conf/triggers.yaml`)

Imperium מחזיק מכונת מצבים דטרמיניסטית בזיכרון (`local_model_router/service/harness_triggers.py`) שמנהלת אוטומטית את חלוקת המשאבים בין סלוט ה-GPU הראשי (`slot_chat`) לבין סלוט הגיבוי החם על ה-CPU (`utility_cpu`, בעלות 0 VRAM).

כל שינויי ההצמדה (`pin`) מתבצעים **בזיכרון התהליך בלבד** (ללא כתיבה חוזרת ל-`conf/harnesses.yaml` בדיסק), וללא שמירת תוכן פרומפטים בלוגים או בטלמטריה.

---

## 1. טבלת מקרים, טריגרים ותגובות קבועות

| מזהה טריגר | איך הוא מזוהה (Trigger) | פקודות ותגובה קבועה ב-Imperium | מקרי קצה שמטופלים בקוד |
| :--- | :--- | :--- | :--- |
| **`router_startup`** (עליית Imperium) | עליית השירות ב-`app.py` (`lifespan`) | מדליק במקביל את `slot_chat` (GPU) ואת `utility_cpu` (ב-RAM) כשבקרת הצי פעילה. | אם `utility_cpu` נכשל בעלייה, נרשמת אזהרה מבוקרת והראוטר ממשיך לשרת מה-GPU בלי לקרוס. |
| **`agent_zero_ingress`** (פעילות סוכן אפס) | בקשת השלמה חיה (`POST .../chat/completions`) מנתיב `/harnesses/agent_zero/...` או `X-App-Id: agent_zero` | 1. מוודא ש-`utility_cpu` דולק ובריא.<br>2. מעביר מיידית את `hermes/default` מ-`slot_chat` אל `utility_cpu` (CPU).<br>3. מצמיד את חיבורי `agent_zero` (`chat`, `utility`, `uncensored_strong`) ל-`slot_chat` (GPU).<br>4. מפעיל שעון שהייה (`agent_zero_idle_ttl_seconds`). | • **בדיקות `/models` או `/health` מה-Launcher לא מפעילות סרק** — רק קריאת inference אמיתית או פקודת הפעלה מפורשת.<br>• **שיחה פעילה של Hermes באמצע זרימה (Streaming):** לא נקטעת; מסתיימת על ה-GPU, ורק הפנייה הבאה עוברת ל-CPU.<br>• **כשל ב-`utility_cpu`:** Fail-safe — אם ה-CPU לא זמין, Hermes נשאר על ה-GPU עם קוד אזהרה `trigger_cpu_standby_unavailable`. |
| **`agent_zero_idle`** (סיום עבודה / חוסר פעילות של סוכן אפס) | 0 בקשות פעילות של סוכן אפס + חלף זמן ה-TTL מהתשובה האחרונה (נבדק בכל כניסת Hermes וב-`/fleet/triggers`) או פקודת כיבוי מפורשת | מחזיר את `hermes/default` אל מודל ה-GPU הפעיל (`slot_chat`), ומשאיר את `utility_cpu` חם ב-RAM למעבר הבא ב-0ms. | • **משימה ארוכה של סוכן אפס:** מונה `active_agent_zero_requests` מונע פקיעת TTL כל עוד בקשה פתוחה; השעון מתחיל לספור **רק מסיום התשובה**.<br>• **מצב `a0_uncensored_strong` פעיל:** איפוס Idle לעולם לא מחזיר את Hermes בטעות למודל GPU לא-מצונזר. |
| **`a0_uncensored_strong` ↔ `balanced`** (החלפה חמה של סוכן אפס) | `POST /fleet/mode` | • ב-`a0_uncensored_strong`: מעביר את `hermes` ל-`utility_cpu`, מצמיד את `agent_zero` (`chat` + `utility` + `uncensored_strong`) ל-`slot_chat`, ומחליף חם ב-GPU לפרופיל הלא-מצונזר.<br>• ב-`balanced`: מחליף חם חזרה ל-`local`, ומשאיר את Hermes על ה-CPU עד לאימות בריאות המודל המיושר. | • **כישלון טעינה באמצע ההחלפה החמה:** Hermes ממשיך לעבוד רציף על `utility_cpu` ולא נתקע מול סלוט GPU מת או לא-מצונזר.<br>• מוגן בנעילת `mode_lock` נגד לחיצות כפולות. |
| **`studio_lease_start` / `end`** (רינדור מדיה ב-Studio) | `POST /fleet/slots/slot_chat/stop` עם `reason="studio_lease"` וטעינה חוזרת בסיום | כשמופעל `studio_lease_hermes_cpu: true`: בזמן ש-Studio מחזיק Lease על ה-GPU, `hermes` עובר אוטומטית ל-`utility_cpu`, וחוזר ל-GPU בסיום הרינדור. פרומפט שלא נכנס לחלון ה-CPU ממתין לסיום ה-Lease ורץ על ה-GPU (או מקבל 503 `gpu_leased_by_studio` עם `Retry-After` אם ה-Lease נמשך מעבר להמתנה), במקום `cpu_context_exceeded`. | אם גם סוכן אפס עדיין פעיל בסיום הרינדור, החזקת `agent_zero_active` נשמרת בעדיפות ו-Hermes נשאר על ה-CPU עד שסוכן אפס מסיים. |
| **`gaming` activate / deactivate** (משחק / שחרור מלא של ה-GPU) | `POST /fleet/triggers/event` עם `{"event": "harness_activate", "harness": "gaming"}` | מנקז בקשות פתוחות ועוצר את `slot_chat` (לפינוי מלא של ה-VRAM), מדליק/משאיר את `utility_cpu` ב-RAM ומעביר את `hermes` ל-CPU. ב-`harness_deactivate` מדליק מחדש את `slot_chat` ומחזיר את הריתמות ל-GPU. | הפסקה מבוקרת של תהליך `llama-server` שבבעלות Imperium בלבד; הפעלה כפולה היא אידמפוטנטית. |
| **`pi_fanout`** (הזמנת הקשר של Pi) | `POST /fleet/capacity/reservations` כל עוד יש חברים חיים, ושחרור ב-`DELETE` או בפקיעת TTL | מעביר את `hermes/default` אל `utility_cpu` מיד כשההזמנה הראשונה נכנסת. Pi נשאר על `slot_chat`. אחרי שהחבר האחרון נעלם ההחזקה נשארת `T_cool` ואז Hermes חוזר ל-GPU עם `P - M`. | בקשה של Hermes שכבר התחילה מסיימת על הסלוט שבחרה. פרומפט שלא נכנס לחלון ה-CPU נדחה ב-`cpu_context_exceeded`; מגבלת השלמה גדולה מדי נחתכת. אם `utility_cpu` לא בריא, Hermes נשאר על ה-GPU ו-`N_eff` סופר גם אותו. |

---

## 2. נקודות קצה לבקרה ותצפית

- **`GET /fleet/triggers`** — מציג את המצב החי: החזקות פעילות (`active_holds`, כולל `pi_fanout`), האם Hermes באמת על ה-CPU בגלל fanout (`fanout_shifts_hermes`), מספר בקשות פעילות של סוכן אפס, זמן נותר עד חזרת Hermes ל-GPU, הצמדות נוכחיות (`hermes_pin`, `agent_zero_pins`), ויומן 32 המעברים האחרונים עם `reason_code`. אותו דגל יושב גם ב-`GET /fleet/capacity` תחת `context_budget.fanout_shifts_hermes`.
- **`POST /fleet/triggers/event`** (מוגן ב-`A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1` ובמפתח API כשמוגדר):
  - הפעלה יזומה של ריתמה לפני שליחת הטוקן הראשון (למשל בעליית קונטיינר סוכן אפס או פתיחת משחק):
    ```json
    {"event": "harness_activate", "harness": "agent_zero"}
    ```
  - כיבוי יזום שמחזיר את Hermes מיד ל-GPU בלי להמתין ל-TTL:
    ```json
    {"event": "harness_deactivate", "harness": "agent_zero"}
    ```

## Admission measurements

Use GET /fleet/capacity and inspect shadow by priority. Counters reset with
the process. Each local capacity attempt counts once, including unavailable
and idle slots. On a contended slot the router estimates the whole prompt at
arrival (cache_guess). It checks measured rates for this slot and the next
concurrency level. Missing rates count as unknown. The shadow:decode_floor
and shadow:ttft counters describe estimated violations. shadow:cpu_overflow
requires eligible work and a measured CPU service time. Pinned work stays
on its selected server. These counters never change admission.

For a matching completed request with cache_n and an admission-time prefill
rate and deadline, cache_measured counts the sample. shadow:ttft_measured
counts violations using uncached tokens. shadow:ttft_saved_by_cache counts
estimated misses that fit only with the observed cache. These are retrospective
estimates. Cache size is unavailable before a reply. Do not subtract an
earlier request's cache from a new prompt or its KV reservation. Compare
counts over a representative week before considering any enforcement.
