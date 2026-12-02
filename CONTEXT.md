# CONTEXT.md — PackProof Inspection (PPI)

## 1. Обзор проекта и бизнес-модель (Seller-Only)
- **Название:** PackProof Inspection (PPI)
- **Продакшн-домен:** `https://packproofinspection.com`
- **Назначение:** B2B-сервис криптографически подтверждённой видеофиксации отправлений **строго для интернет-продавцов** (eBay, Kleinanzeigen, Amazon, собственные магазины; споры в PayPal, Klarna, DHL, Hermes).
- **Ключевой принцип (без съёмки покупателем):** Покупатели **не** привлекаются к съёмке распаковки. Продавец снимает упаковку товара в один непрерывный кадр с камеры браузера (загрузка готовых файлов с диска запрещена) и получает цифровой сертификат (`/report/...`) с `SHA-256` хэшем, серверным временем и QR-кодом. При получении спорного возврата продавец на своём складе снимает второе видео — вскрытие возвратной посылки (`Retouren-Check`) в ту же карточку.
- **Язык интерфейса и юридических страниц:** Немецкий (`de`), с атрибутом `translate="no"` на ключевых UI-элементах.

## 2. Текущий стек и инфраструктура (Production)
- **Backend:** Python 3.14, FastAPI, Uvicorn (`app.py` в корне репозитория).
- **Хостинг:** Render (`Start Command`: `uvicorn app:app --host 0.0.0.0 --port $PORT`, `Auto-Deploy` из ветки `main` репозитория `kotiklenki-source/packproof-landing`).
- **База данных:** Neon PostgreSQL (`DATABASE_URL`).
- **Объектное хранилище видео:** Cloudflare R2
  - Бакет: `packproof-videos` (регион `Automatic`, S3-совместимый API через `boto3`, включён `Public Development URL`).
  - Lifecycle Rules: `auto-delete-videos` (автоматическое удаление видеофайлов через **180 дней** — максимальный срок споров PayPal Käuferschutz) + `Default Multipart Abort Rule`.
- **Email-уведомления:** Resend HTTPS API (сброс пароля и сервисные письма с домена `packproofinspection.com`).
- **Frontend:** Серверный рендеринг Jinja2 (`templates/`), тёмная тема PPI, локальный буфер видеосегментов в браузере через **IndexedDB** для защиты от обрыва интернета во время записи.

## 3. Структура файлов репозитория
- `app.py` — основной сервер FastAPI (все маршруты страниц, API, авторизация, работа с БД Neon, R2 и Resend).
- `requirements.txt` — зависимости Python.
- `templates/` — HTML-шаблоны:
  - `index.html` — лендинг (главная страница).
  - `login.html` — регистрация и вход (`/login`, спиннеры отправки, защита от двойного клика).
  - `forgot_password.html` — восстановление пароля через Resend.
  - `dashboard.html` — личный кабинет продавца (`/app`).
  - `inspection.html` — создание инспекции и запись видео упаковки продавцом (`/inspection`, поддержка трек-номеров и галочки `Auftragsnummer`).
  - `report.html` — цифровой сертификат доказательства с видео и `SHA-256` хэшами (`/report/...`).
  - `verify.html` — страница публичной/PIN-проверки статуса сертификата посылки (переводится в режим проверки без съёмки покупателем).
  - `admin.html` — панель администратора.
  - `admin_promos.html` — закрытая админ-панель генерации промокодов и 1-клик выдачи VIP-безлимита (`/admin/promos`).
  - `impressum.html` и `datenschutz.html` — актуальные юридические страницы (DSGVO / Stand: November 2026, оператор: Yevhenii Banko, Bayreuth).
  - `_mobile_base_styles.html` и `_mobile_drawer.html` — общие Jinja2-партиалы для Mobile-First CSS (защита от горизонтального скролла и авто-зума iOS/Android, перенос длинных SHA-256/URL) и выезжающего левого бургер-меню на экранах `< 768px`.

## 4. Переменные окружения (настроены на Render -> Environment)
`DATABASE_URL`, `SECRET_KEY`, `ADMIN_EMAIL`, `R2_ACCOUNT_ID`, `R2_BUCKET_NAME` (`packproof-videos`), `R2_ACCESS_KEY`, `R2_SECRET_KEY`, `R2_PUBLIC_URL`, `RESEND_API_KEY`, `MAIL_FROM`.
*(Локально в репозитории `.env` не хранится и не коммитится).*

## 5. Уже реализовано в продакшене
- Сквозной цикл: регистрация/вход → создание отправки с валидацией трек-номеров (DHL, UPS, DPD, Hermes, GLS) и необязательным полем `customer_ref` → запись видео без звука (750 kbit/s, IndexedDB, запрет перезаписи дубля) → загрузка в R2 → отображение в `/report/...`.
- Сценарий **«Retouren-Check»** (`/inspection?mode=retoure&tracking_id=...` + `/api/upload-retoure`): фиксация вскрытия возвратной посылки на складе продавца (1 видео отправки + 1 видео возврата) и связка **«Versand → Retoure»** в `/report/...` с DSGVO-маскированием `customer_ref`.
- Мгновенный поиск в кабинете (`/app`) по имени покупателя / номеру заказа, трек-номеру, дате и статусу возврата + кнопка `Retoure dokumentieren` / бейдж `Retoure geprüft`.
- Автоудаление видео в Cloudflare R2 через 180 дней (максимальный срок PayPal Käuferschutz) с проверкой срока и корректной DSGVO-плашкой в `/report/...`.
- Приватность DSGVO в браузере: запись строго без звука (`audio: false`), автоматическое локальное мозаикирование головы на `<canvas>` через `@mediapipe/tasks-vision` (`PoseLandmarker Lite` + `FaceDetector`, 10×10 px) до кодирования `MediaRecorder` (`videoBitsPerSecond: 750000`), принудительные немецкие подсказки HTML5-валидации во всех формах и актуальные `datenschutz.html` / `impressum.html` (Stand: November 2026).
- Система квот (`video_credits`, стартовые 25 проверок, `unlimited_until`, `is_unlimited`), промокоды (`PromoCode`, `PromoRedemption`, `POST /api/promo/redeem`, закрытая панель `/admin/promos`), антифрод-реферальная программа (`PP-XXXXXX`, +15/+15 проверок после 3-й загрузки приглашённого), превью будущей сетки тарифов в кабинете и приветственное HTML-письмо через Resend.
- Полная мобильная адаптация (Mobile-First UX) и PWA-поддержка: `/manifest.json` (`standalone`, `#0b1120`) + `/ppi-icon.svg`, мета-теги `viewport`/`theme-color`/`apple-mobile-web-app-capable` во всех шаблонах, выезжающее левое бургер-меню (`< 768px`) с защитой `{% if user and user.is_admin %}` и закрытием по `✕`/backdrop/`Escape`, `font-size: 16px` на полях ввода против авто-зума, карточный мобильный вид таблиц в `/admin/promos`, а также складской режим камеры в `/inspection` (задняя камера по умолчанию `facingMode: { ideal: "environment" }`, кнопка «Kamera wechseln» и `max-height: 42vh` превью).
- Сброс пароля через Resend, блокировка одноразовых email-доменов, rate limiting и защита форм от повторной отправки.

## 6. План дальнейшей разработки (выполнять строго по порядку)

### Шаг 1. Рефакторинг `report.html` и маршрута `/report/...` в `app.py` (Сертификат продавца + 180-дневное автоудаление R2) — ✅ Выполнено
- Убрать из сертификата ожидание видео от покупателя; сделать главный акцент на видеодоказательстве упаковки продавца, трек-номере / `Auftragsnummer`, точном времени фиксации и `SHA-256` хэше (готовый формат для апелляций PayPal / eBay / DHL / полиции).
- Через 180 дней R2 удаляет видеофайлы, но запись в Neon остаётся. Вместо битого плеера с ошибкой `404` страница проверяет срок хранения / доступность файла и выводит аккуратную плашку на немецком языке: 180-дневный срок хранения видео истёк согласно DSGVO / PayPal-Käuferschutz, но сам криптографический сертификат, временная метка и `SHA-256` хэш остаются действительными.

### Шаг 2. Доработка `IndexedDB` и запрет перезаписи дубля (`inspection.html` + `app.py`) — ✅ Выполнено
- Доработан буфер `IndexedDB`: сохранение итогового собранного файла и клиентского `SHA-256` хэша при нажатии «Стоп» для автоматической докачки при обрыве сети.
- Заблокирована возможность переснять видео поверх уже зафиксированной отправки (принцип одного дубля без подмены).
- Сжатие видео (`audio: false`, `videoBitsPerSecond: 750000`) и удаление клиентского PIN-кода / QR распаковки покупателя.

### Шаг 3. Фиксация вскрытия возвратов продавцом (`Retouren-Check`) + `customer_ref` + живой поиск — ✅ Выполнено
- В БД добавлены nullable-колонки `customer_ref`, `retoure_video_url`, `retoure_sha256`, `retoure_created_at` с безопасными SQL-миграциями при старте.
- В `/inspection` добавлено поле `Kundenname / Bestellnummer (optional)` и режим возврата `/inspection?mode=retoure&tracking_id=...` (с сохранением живой камеры `audio: false`, `750000`, `IndexedDB` и запретом перезаписи).
- В `dashboard.html` добавлены мгновенный JS-поиск и кнопка **«Retoure dokumentieren»** / бейдж **«Retoure geprüft»**.
- В `report.html` выводятся DSGVO-маскированный `customer_ref` и хронологическая связка **«Versand → Retoure»** с независимым 180-дневным контролем хранения для обоих видео.

### Шаг 4. Приватность DSGVO в браузере и проверка юр. блока — ✅ Выполнено
- Запись строго без звука (`audio: false` в `getUserMedia`) и битрейт `videoBitsPerSecond: 750000`.
- Добавлено автоматическое размытие/мозаикирование всей головы на промежуточном `<canvas>` в браузере (гибридный мульти-персонный детектор `@mediapipe/tasks-vision` `PoseLandmarker Lite` + `FaceDetector`, плотная непрозрачная мозаика `10×10` px в скруглённой капсуле, удержание 1000 мс, переключатель «DSGVO-Gesichtsschutz aktiv») до кодирования `MediaRecorder` и отправки в R2.
- Добавлены принудительные немецкие подсказки HTML5-валидации (`oninvalid` / `oninput`) для всех `required` и `type="email"` полей в `templates/`.
- Актуализированы `datenschutz.html` и `impressum.html` (Stand: November 2026, модель только для продавца, 180-Tage-Aufbewahrungsfrist gemäß Art. 6 Abs. 1 lit. f DSGVO, без звука, локальное размытие лиц, Auftragsverarbeiter: Render, Neon PostgreSQL, Cloudflare R2, Resend; § 5 DDG).

### Шаг 5. Актуализация главной страницы, RFC 3161 TSA и панель статистики — ✅ Выполнено
- Обновлена главная страница `templates/index.html` под модель Seller-Only: карточка «Retouren-Eingangsprüfung», статичные карточки без вводящего в заблуждение клик-эффекта, центральная кнопка CTA «Jetzt Versand dokumentieren» и UWG-безопасный блок доверия (4 технических показателя при `< 100` захешированных видео, автоматический переход на живые счётчики из БД при `>= 100`).
- В `app.py` и `templates/report.html` добавлен независимый криптографический штамп времени **RFC 3161 TSA** (`tsa_token_b64`, `tsa_provider`, `tsa_stamped_at`, запрос DER `TimeStampReq` для SHA-256 на `DigiCert TSA` с fallback на `FreeTSA`), маршрут скачивания `GET /api/tsa/{tracking_id}` (`packproof_{tracking_id}.tsr`, `application/timestamp-reply`), бейдж «RFC 3161 Zeitstempel verifiziert» и кнопка скачивания `.tsr`.
- В `templates/dashboard.html` и `/app` добавлена компактная верхняя панель с 3 показателями: «Prüfungen diesen Monat», «180-Tage PayPal-Käuferschutz-Archiv aktiv» и «Tarif: Starter / Beta-Zugang».

## 7. Строгие правила работы с кодом для AI
- Не переписывать проект на Flask или SQLite — используется строго **FastAPI (`app.py`) + Neon PostgreSQL (`DATABASE_URL`) + Cloudflare R2**[cite: 14].
- Не добавлять съёмку со стороны покупателя, складской каталог автозапчастей или модуль бухгалтерских счетов.
- Все HTML-шаблоны отдаются только из папки `templates/` через `templates.TemplateResponse(request=request, name="...")`[cite: 14].
- Сохранять тёмную тему PPI и атрибут `translate="no"` на ключевых элементах интерфейса[cite: 14].
- Перед выдачей кода всегда сверяться с текущими названиями таблиц, моделей и колонок в `app.py`[cite: 14].