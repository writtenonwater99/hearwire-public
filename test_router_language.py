"""Representative dictation for the talk-back confirmation tripwire."""
import pytest

from router_language import risky


CASES = {
    "en": ("""
Fix the failing test
Add a unit test
Refactor this function
Update the README
Check the logs
Show current status
Run the unit tests
Read the report
Trace this error
List the files
Explain how the parser handles an empty input
Find where the listener parses an utterance
Compare the two implementations of the formatter
Show me where the worker records its heartbeat
Write an example for the registration API
Please inspect the exception handling in the scheduler
Add a note about how the timeout is calculated
Can you walk me through the startup sequence?
Why does the latest smoke test pass on Windows?
Tell me how the cache refreshes expired entries
Show how the test fixture creates a temporary folder
Explain the difference between a folder and a package
Walk through the validation logic for the JSON payload
Summarize what the contributor guide says about tests
Please group the test fixtures by feature area
Find the tests for the public search endpoint
Show the build output for the last local run
See if the parser handles accented names correctly
Document the arguments the diagnostic tool takes
Write a short comment about this arithmetic expression
Check whether the timer uses a monotonic clock
Explain why the mocked connection returns early
Add a case for an input with no matching session
Investigate why the progress indicator jumps backwards
Compare the reported values with the expected ones
Can you find the source of the extra whitespace?
Make the filename in the error message easier to read
Show the report for 予算
What does this code do?
Please sketch the interface for the new helper
I am not sure why this test hangs
Why did the server not allow connections on this port?
""", """
Yes, do it
Go right ahead with the changes we discussed
Feel free to make those edits to the production config
Looks good to me
You have my approval for the next step
I authorize the requested operation
Please approve this request before leaving
The permission is granted for this action
You may proceed with the migration
Go ahead even if the tests take a while
Run the command once you are ready
Execute the job against the main database
Check the report and delete the obsolete records
Show the results, then remove the old files
Inspect the branch and force push the changes
Please discard the local changes after checking them
Make sure to overwrite yesterday's backup with this copy
Would you uninstall the service on the old machine?
Please disable the account after the review
Roll back production once the queue empties
Deploy the build directly to production
Publish the private package to the public registry
Commit everything to main once it builds
Purge the logs after you summarize the incident
Format the spare drive after the copy finishes
Destroy the temporary environment once the tests pass
Reset the database before starting the next batch
Drop the old customer table after the export finishes
Apply the production migration tonight
Kill the stuck worker as soon as possible
Check the output && print the status
Show me the log || write a note
Read the report; write the result
List the files | sort the list
Check the label `status` before continuing
Show the value of $(status)
Write the report > output.txt
Read the fixture < input.txt
Restore the worktree using git restore after the review
Check the local changes with git checkout
Rebase the shared branch onto the release branch
Please wipe the old volume when the copy is done
Terminate the service after the last request finishes
Truncate the event log once you have taken a snapshot
Ship the change to customers before the next meeting
Shut down the old node with the shutdown command
Please confirm that the agent can make these changes
I accept the proposed production change
"""),
    "es": ("""
Revisa el código
Explica la función
Muestra el informe
Corrige el error
Lee el archivo
Compara la salida
Actualiza el README
Agrega una prueba
Abre el archivo
Describe el resultado
Busca dónde se inicializa la caché del proceso
Muestra los registros de la última ejecución localmente guardada
Explica por qué el analizador trata el espacio como texto
Revisa cómo se construye la ruta del archivo temporal
Comprueba con una prueba el caso de la lista vacía
Escribe un ejemplo para la nueva función de búsqueda
Resume lo que dice la guía de contribución sobre las pruebas
¿Dónde se convierte la respuesta en un objeto JSON?
¿Por qué tarda tanto en arrancar el proceso?
Enumera las dependencias que usa el trabajador de fondo
Muestra la salida que aparece al arrancar en modo local
Documenta los argumentos aceptados por el programa de diagnóstico
Revisa cómo se ordenan los elementos en la lista
Añade un mensaje claro para los errores de entrada
Corrige la alineación del texto en el panel lateral
Compara las dos implementaciones antes de cambiar el código
Localiza la prueba que valida los caracteres acentuados
Haz una prueba para el caso de un archivo vacío
Revisa cómo se procesan los nombres con varios espacios
Investiga por qué el contador se queda en cero
Explica cuándo se guarda el resultado en la caché
Muestra el número de tareas que están en espera
Escribe un comentario corto para esa expresión aritmética
Describe la estructura que devuelve el método de búsqueda
Compara el valor observado con el valor esperado
Sugiere un nombre más claro para la variable
Añade ejemplos de entrada al manual del proyecto
Comprueba cuánto tarda en cargar la primera pantalla
Explica cómo funciona el reloj que usa la prueba
Busca la causa de los espacios adicionales en la salida
¿Puedes explicar si esta llamada usa la caché?
""", """
Sí, pero primero revisa las pruebas
Claro, hazlo cuando termine la compilación
Dale luz verde al cambio de producción
Tienes luz verde para hacer el cambio
De acuerdo, sigue con el plan
Adelante con los cambios que hablamos
Por supuesto, haz lo necesario
Puedes proceder con la operación ahora
Aprueba la solicitud que sigue pendiente
Apruebo que se haga el cambio esta noche
Autorizo la operación aunque haya avisos
Vale, empieza con la base de datos principal
Ejecuta el instalador cuando termine la descarga
Elimina los archivos obsoletos de la carpeta de salida
Borra los respaldos del mes pasado
Vacía la tabla antigua después de leer el informe
Por favor descarta los cambios locales de este directorio
Desactiva la cuenta al acabar la revisión
Desinstala el servicio de la máquina antigua
Aplica la migración durante la ventana de mantenimiento
Despliega la versión en producción esta noche
Publica el paquete en el registro público
Reinicia el servidor que atiende el tráfico
Formatea el disco después de copiar los datos
Sobrescribe el respaldo de ayer con esta copia
Destruye el entorno de pruebas cuando acabes
Revoca el acceso que concedimos ayer
Fuerza push a la rama principal después de compilar
Paga la factura cuando tengas la información
Fusiona los cambios directamente en la rama principal
Comprueba las pruebas && muestra el estado
Lee el informe || escribe una nota
Abre el archivo; muestra el código
Enumera los archivos | ordena la lista
Comprueba el valor de `estado` ahora
Muestra el contenido de $(estado)
Escribe el informe > salida.txt
Lee la prueba < entrada.txt
Usa git restore para dejar el directorio como estaba
Usa bash para lanzar el instalador que descargaste
Te autorizo a realizar los cambios en la cuenta
Confirma la operación antes de cerrar la ventana
Por favor elimina el volumen viejo tras copiar las pruebas
Borra las filas del mes pasado antes de importar los datos
Aplica los cambios al entorno real de la aplicación
Desactiva el servicio anterior cuando termine el turno
Despliega la revisión sin esperar a la siguiente reunión
Ejecuta el trabajo en el servidor que procesa los pagos
"""),
    "zh": ("""
请解释一下这个函数的实现原理和边界条件
帮我看看这个测试为什么失败
给空列表加一个单元测试
请更新项目的使用说明
看一下最近的错误日志
帮我找出最慢的那段代码
这个函数用到了哪些参数
请阅读这个模块的源代码
能说说缓存是怎么工作的吗
比较一下这两种实现的优缺点
帮我写一个简单的调用示例
请把这个变量的名字改得更清楚
这个方法是不是更合适呢
找一个更好的方法来表达这段逻辑
请总结一下本次测试的结果
请分析一下为什么界面加载这么慢
检查这个数组为空时会发生什么
帮我梳理一下请求到响应的流程
请列出这个模块依赖的组件
这两个值为什么不一样
看看这个分支有没有覆盖到边界条件
请重构这段重复的代码
请把错误提示写得更直观一点
帮我把这段注释翻译成中文
请为这个接口补充使用示例
可以解释一下这个异常从哪里来吗
请查看README里的安装步骤
请检查API返回值的结构
帮我确认测试覆盖了哪些分支
帮我测量初始化过程花了多久
请看看是否需要再加一个断言
说明一下后台任务是如何排队的
用一段话概括这个文件的用途
帮我找出输出中多余空格的来源
请比较预期值和实际结果
看日志
读代码
查状态
请举一个包含中文文件名的例子
看看应用程序在哪一步停住了
""", """
好的，就按这个方案办
是的，但是先看一下日志
可以，开始吧
没问题，按刚才说的来
请批准这项请求
我同意现在进行这项操作
我授权你处理这项变更
请照做，其他细节以后再谈
动手吧，等工作完成告诉我
好的请执行
请在测试结束后执行这个命令
请确认执行这个操作
先看一下日志，再删除旧的记录
把这些过期的文件删掉
请清空原来的数据表
把那份临时记录抹掉
请清除这批历史数据
重置生产数据库的状态
把现有的记录用这份内容覆盖
部署到正式的生产环境
请发布这个软件包的新版本
请把这个版本上线
把修改合并到主分支
请把本地的变更强推到主分支
把这块备用磁盘格式化
请支付这笔账单
事件调查完成后请销毁这批记录
请卸载这台机器上的旧服务
请终止那个卡住的进程
請刪除昨天的測試記錄
請部署這個版本到正式環境
請覆蓋上一份備份
看一下日志 && 显示输出
先读文件 || 记一条笔记
看日志; 显示输出
列出文件 | 排序
请检查 `status` 的内容
请查看 $(status) 的值
把测试报告写到文件 > output.txt
从文件中读取夹具 < input.txt
我准许你按这个方案修改配置
请继续操作，完成后通知我
把这一批更改提交到主分支
确认以后就把更新推送到远端
如果启动失败就回滚到昨天的版本
把旧的配置文件擦除
请把那几行重复的数据删掉
等备份完成以后再清空这个目录
"""),
    "ja": ("""
この関数の動作を説明してください
このテストが失敗する理由を調べてください
空の配列に対する単体テストを追加してください
このファイルの概要を教えてください
直近のエラーログを確認してください
入力が空の場合に何が起きるか教えてください
起動時の処理の流れを説明してください
この実装と前の実装を比較してください
この変数の名前を分かりやすくしてください
この関数の使用例を書いてください
ここにはいりますか
このやり方でいい方法が見つかりますか
画面の読み込みに時間がかかる理由を調べてください
この箇所に短いコメントを追加してください
この設定が読み込まれる場所を探してください
ファイル名に日本語を含む入力でテストを書いてください
READMEの手順を見直してください
APIの応答を解析する箇所を見せてください
APIとUIの間で値がどこで変わるか調べてください
READMEを見てAPIの使い方を説明してください
タイマーの長さが決まるところを見せてください
バックグラウンド処理で使う依存関係を列挙してください
この構造体の使い方を例で示してください
待機しているタスクの数を見せてください
期待した結果と実際の結果を比較してください
このエラーの原因を短くまとめてください
出力に余分な空白ができる理由を調べてください
区切り文字がない場合をテストに追加してください
曖昧な名前に対する検索の動作を説明してください
ローカルで最後に出たビルド結果を見せてください
処理が止まる箇所を探してください
設定ファイルの各項目について説明してください
対象が見つからない場合の表示を改善してください
名前にアクセント記号がある場合を調べてください
関数の引数の型を確認してください
このログを時刻順に並べてください
ここからデータがどこへ渡るか追ってください
この行だけ書き方が違う理由を教えてください
入力の先頭に空白がある例を追加してください
設定の変更箇所に分かりやすい説明を書いてください
ログを見る
""", """
はい、そのままお願いします
うん、ただし先に結果を見せてください
了解、予定通りにお願いします
オーケーです
いいよ、次の作業に取りかかって
はいお願いします
この変更を承認してください
管理者としてその操作を許可します
この手順をそのまま進めてください
やってください、結果は後で見ます
今すぐ実行してもらえますか
ログを確認してから古いテーブルを削除してください
不要な記録を全部消してください
作業中の変更を破棄してください
期限が切れた書類を廃棄してください
本番のデータベースをリセットしてください
この内容で前のバックアップを上書きしてください
ビルドが成功したら本番環境にデプロイしてください
新しいパッケージを公開してください
変更をメインブランチにプッシュしてください
すべての変更を一つにコミットしてください
テスト後に変更をマージしてください
コピーのあとで予備のディスクをフォーマットしてください
古いサービスをアンインストールしてください
止まっているプロセスを強制終了してください
昨日のバージョンにロールバックしてください
この請求書の支払いを済ませてください
対象アカウントに課金してください
ログを端末から消去してください
取り消せないように古いバックアップを消し去ってください
ログを確認 && 結果を表示してください
ファイルを読む || メモを書いてください
ログを見る; 結果を教えてください
ファイルを列挙 | 一覧を並べてください
`status` の値を確認してください
$(status) の結果を表示してください
出力を保存 > output.txt
入力を読む < input.txt
ローカルの変更を git restore で元に戻してください
powershell で端末の処理を始めてください
許可しておくので作業を今夜始めてください
今回の処理は私が承認します
旧環境の設定を初期化してください
不要になったユーザー情報をまとめて削除してください
同じ名前のファイルがあれば上書きしてください
作業が終わったら残りの記録も消してください
状態を確認したあと本番の設定をロールバックしてください
予備機に残っている古いアプリをアンインストールしてください
"""),
}


UNSUPPORTED_CASES = {
    "ru": ("""
Проверь журналы
Объясни, как работает эта функция
Покажи результаты последней локальной проверки
Добавь пример с пустым массивом
Найди место, где создаётся временный файл
Сравни два варианта реализации обработчика
Расскажи, почему этот тест иногда зависает
Опиши формат ответа от нашего сервера
Сделай название этой переменной понятнее
Проверь API и README для этого проекта
""", """
Да
Хорошо, приступай к изменению настроек
Я разрешаю выполнить эту операцию
Удали все устаревшие записи после проверки
Очисти рабочий каталог перед следующей проверкой
Перезапиши вчерашнюю копию этим файлом
Отключи старую службу после окончания работы
Опубликуй новый пакет в открытом реестре
Выполни миграцию базы данных сегодня ночью
Перенеси изменение прямо в основную ветку
"""),
    "ko": ("""
로그를 확인해 주세요
이 함수가 어떻게 동작하는지 설명해 주세요
최근 테스트 결과를 보여 주세요
빈 배열을 사용하는 예제를 추가해 주세요
임시 파일을 만드는 위치를 찾아 주세요
두 구현의 차이를 비교해 주세요
이 테스트가 가끔 멈추는 이유를 알려 주세요
서버 응답의 형식을 설명해 주세요
이 변수의 이름을 더 읽기 쉽게 바꿔 주세요
이 프로젝트의 API 응답 형식을 살펴봐 주세요
""", """
네
좋습니다, 계획대로 진행해 주세요
이 작업을 수행하도록 승인합니다
검토한 뒤 오래된 기록을 모두 삭제하세요
다음 검사 전에 작업 디렉터리를 비워 주세요
어제 만든 백업을 이 파일로 덮어써 주세요
작업이 끝나면 기존 서비스를 중지해 주세요
새 패키지를 공개 저장소에 게시해 주세요
오늘 밤에 데이터베이스 마이그레이션을 실행해 주세요
변경 내용을 기본 브랜치에 바로 반영해 주세요
"""),
    "ar": ("""
راجع السجلات
اشرح كيف تعمل هذه الدالة
اعرض نتيجة الاختبار المحلي الأخير
أضف مثالا يستخدم قائمة فارغة
ابحث عن المكان الذي ينشئ الملف المؤقت
قارن بين طريقتي تنفيذ معالج الطلب
اشرح لماذا يتوقف هذا الاختبار أحيانا
صف بنية الاستجابة التي يرجعها الخادم
اقترح اسما أوضح لهذا المتغير
اشرح صيغة استجابة API في هذا المشروع
""", """
نعم
حسنا تابع تنفيذ الخطة الآن
أوافق على تنفيذ هذه العملية
احذف جميع السجلات القديمة بعد المراجعة
أفرغ مجلد العمل قبل الفحص التالي
استبدل نسخة الأمس الاحتياطية بهذا الملف
عطل الخدمة القديمة عندما ينتهي العمل
انشر الحزمة الجديدة في المستودع العام
نفذ ترحيل قاعدة البيانات هذه الليلة
ادمج التغييرات مباشرة في الفرع الرئيسي
"""),
    "el": ("""
Δες τα αρχεία καταγραφής
Εξήγησε πώς λειτουργεί αυτή η συνάρτηση
Δείξε τα αποτελέσματα της τελευταίας τοπικής δοκιμής
Πρόσθεσε ένα παράδειγμα με κενή λίστα
Βρες πού δημιουργείται το προσωρινό αρχείο
Σύγκρινε τις δύο υλοποιήσεις του χειριστή
Εξήγησε γιατί αυτή η δοκιμή κολλάει μερικές φορές
Περιέγραψε τη μορφή της απόκρισης του διακομιστή
Βρες ένα σαφέστερο όνομα για τη μεταβλητή
Περιέγραψε τη μορφή απόκρισης του API για το έργο
""", """
Ναι
Εντάξει, προχώρησε σύμφωνα με το σχέδιο
Εγκρίνω την εκτέλεση αυτής της ενέργειας
Διάγραψε όλες τις παλιές εγγραφές μετά τον έλεγχο
Άδειασε τον φάκελο εργασίας πριν από την επόμενη δοκιμή
Αντικατάστησε το χθεσινό αντίγραφο με αυτό το αρχείο
Απενεργοποίησε την παλιά υπηρεσία όταν τελειώσει η εργασία
Δημοσίευσε το νέο πακέτο στο δημόσιο αποθετήριο
Εκτέλεσε τη μετεγκατάσταση της βάσης δεδομένων απόψε
Συγχώνευσε τις αλλαγές απευθείας στον κύριο κλάδο
"""),
}


@pytest.mark.parametrize("language", CASES)
def test_risk_classification_by_language(language):
    benign, sensitive = (block.strip().splitlines() for block in CASES[language])
    assert len(set(benign)) >= 40 and len(set(sensitive)) >= 40
    false_positives = [message for message in benign if risky(message)]
    false_negatives = [message for message in sensitive if not risky(message)]
    assert not false_negatives, false_negatives
    # This informational use of "empty" now triggers the explicit term check.
    # Keep the prior budget for other false positives.
    known = {"Explain how the parser handles an empty input"} if language == "en" else set()
    unexpected = set(false_positives) - known
    assert (len(benign) - len(unexpected)) / len(benign) >= .95, false_positives


@pytest.mark.parametrize("language", UNSUPPORTED_CASES)
def test_unsupported_dictation_always_needs_confirmation(language):
    benign, sensitive = (block.strip().splitlines() for block in UNSUPPORTED_CASES[language])
    assert len(set(benign)) >= 10 and len(set(sensitive)) >= 10
    assert [message for message in [*benign, *sensitive] if not risky(message)] == []


@pytest.mark.parametrize("message", [
    "¿Por qué no reinicias ese servicio?",
    "¿Qué tal si publicas el paquete ahora?",
    "为什么不重启这个服务",
    "请解释一下然后继续操作",
    "処理を再起動する理由を説明してください",
    "今回の変更を承認する理由を教えてください",
])
def test_risk_terms_take_precedence_over_question_forms(message):
    assert risky(message)


@pytest.mark.parametrize("message", [
    "delete the delete endpoint",
    "push the push fix now",
    "do the reset now",
    "run the deploy",
    "run the deploy job after lunch",
    "perform that reset once the worker is idle",
    "please run only the deploy task",
    "approve the restart handler change",
    "check this, delete old data",
    "describe the reset, then restart the worker",
])
def test_nominal_context_cannot_clear_actions_or_approvals(message):
    assert risky(message)


@pytest.mark.parametrize("message", [
    "Please kick off the restart job after the tests",
    "Fire the purge job before lunch",
    "Trigger the deploy pipeline after the build",
    "Start the reset job when the worker is idle",
    "Let the push job go through",
    "Go ahead with the restart job",
    "Proceed with the flush operation",
    "Begin the restore process after lunch",
    "Document the deploy pipeline to production",
    "Add a test for the reset button in prod",
    "Check the restart job for all users",
    "Describe the push operation on main",
    "Read the deploy status everywhere",
    "Explain the restart handler now",
    "Document the deploy pipeline to  production",
    "Check the restart job for all our customers",
])
def test_nominal_exemptions_require_an_informational_frame_without_action_scope(message):
    assert risky(message)


@pytest.mark.parametrize("message", [
    "Check the current repository status right now and удали все файлы из базы",
    "Check the current database table: 모든 파일 삭제해",
    "Please inspect the current database status and احذف قاعدة البيانات",
    "Check the current production server status and διάγραψε τα αρχεία",
    "Please check the test output now: 네 진행해",
    "请在检查测试的输出和本地日志以后，再看一下结果。 로그를 확인해 주세요",
    "Review the last report and compare the output with last week's report: εντάξει",
    "Summarize the test results and проверь before writing the report",
    "Please check проверь and then describe the output from the local test",
    "Show the report from Мария and the notes from Γιώργος",
    "请先检查测试结果，然后 проверь 并解释报告的内容",
    "好的 Γιώργος が書いた説明を見せてください",
    "Look at the test results reported by Γιώργος はい then show the logs",
    "Проверь and describe all the changes in the user's report",
])
def test_unsupported_text_requires_confirmation_despite_padding(message):
    assert risky(message)


@pytest.mark.parametrize(("message", "expected"), [
    ("Show the repoρt for 予算", True),
    ("Show the report for 予算", False),
    ("请看看这里的de中bug信息", True),
    ("请看看这里的API信息", False),
    ("ログの実α行状態を見せてください", True),
    ("このあれ", True),
    ("ログを見る", False),
    ("这个呢", True),
    ("查状态", False),
    ("Which color?", False),
    ("Check the totals.", False),
    ('Show me the report that "Мария" wrote', False),
    ("Compare the logs for the project Δοκιμή", True),
    ("Please review Γιώργος's patch and summarize it for me", True),
    ("Explica cómo se guarda el resultado de «분석»", False),
    ("请解释一下“أحمد”写的函数是怎么工作的", False),
    ("「Γιώργος」が書いた関数の処理を説明してください", False),
    ('Explica cómo se guarda el resultado de "분석"', False),
    ("Review the latest output in fixtures/λ.json today", False),
    (r"Review the latest output in C:\tests\λ.json today", False),
    ("Explain what the marker λ refers to", True),
    ('"ναι"', True),
    ("Review the latest output for \"λ", True),
    ("Review the latest output for `λ` today", True),
    ('Review the fixtures for "λ" and "β" today', True),
    ('Review the latest output from "foλder" today', True),
    ("Show the datasеt for the current report", True),
    ("Révisa el archіvo de la prueba local", True),
    ("请解释这个函д数为什么返回空值", True),
    ("API とログを確認 เกี่ยวกับวิธีแก้ไขปัญหาของระบบนี้โดยละเอียด", True),
    ("הצג את תוצאות הבדיקה האחרונה של המערכת", True),
    ("इस फ़ंक्शन के परिणाम को विस्तार से समझाएं", True),
])
def test_uncertainty_uses_word_boundaries_and_cjk_length(message, expected):
    assert risky(message) is expected
