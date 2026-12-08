# Какие записи можно подавать конвертеру

Общее правило приёмки для всех параметрических датасетов — план с происхождением, успешный нативный CATPart, прочитанное дерево, совпадение с отдельным STEP и проверяемый чертёж. Успех разбора исходного JSON сам по себе даёт только статус pending. В этой версии задействован один общий исполнитель CATIA.

| Ключ dataset | Вход, поддерживаемая история и границы |
|---|---|
| deepcad | Исходный JSON с entities и sequence, плоскость с явной системой координат, контуры из линий/дуг/окружностей, односторонний, двусторонний и симметричный Pad/Pocket, новые тела и пересечение. Для операций после создания нескольких тел требуется однозначная цель. Масштаб mm_per_unit обязателен. Синтезируются независимые размеры и H/V с общими вершинами. Полнота для этой базы проверяется рангом, статусом нативных связей и координатами после открытия. [Код и формат DeepCAD](https://github.com/rundiwu/DeepCAD) |
| fusion | Reconstruction r1.0.1, timeline и данные профиля. Координаты, радиусы, расстояния умножаются на 10, углы остаются в радианах. Используется финальный одноимённый STEP. Переносятся поддерживаемые исходные связи H/V, coincident, tangent, parallel, perpendicular, concentric и размеры, проверяется driving/reference. Эллипсы представлены нативной кривой. Для непериодического нерационального NURBS первого вытягивания сохраняются полюса, степень и узлы. После создания нативного Spline2D исполнитель сверяет коэффициенты граничных кривых обеих крышек через Open CASCADE. Другая база, неоднозначная граница, переменные веса или периодичность ведут к отказу. Ограничения включают выражения, урезанные профили с неоднозначными ссылками, внешние плоскости и часть типов размеров. [Описание авторов и единиц](https://github.com/AutodeskAILab/Fusion360GalleryDataset/blob/master/docs/reconstruction.md) |
| zero | В официальном Parquet есть исполнимый cadquery_file и авторский step_file. Два одноразовых контейнера выполняют один исходник. Первый экспортирует STEP для сверки с авторским, второй трассирует поддерживаемые вызовы. В словаре есть extrude, cut, revolve, loft, sweep, fillet, chamfer, shell, mirror, hole, логические операции и варианты линейных/круговых массивов отверстий. Сложные sweep laws, другие методы CadQuery, генераторы профилей и неоднозначные селекторы дают отказ. [Карточка Zero-to-CAD](https://huggingface.co/datasets/ADSKAILab/Zero-To-CAD-1m) |
| cadfs | Форматированный FeatureScript. В репозитории авторов рендеринг обращается к Onshape API. Локальный разборщик читает подмножество без учётных данных Onshape: datum planes, простые замкнутые области, отрезки, дуги, окружности и экструзии. Полного интерпретатора 15 операций здесь нет. Запросы по истории Onshape, сложные imprint/disambiguation и непереносимые инструкции возвращают ошибку. Используйте STEP соответствующей ревизии. [Рендеринг авторов](https://github.com/VladPyatov/CADFS#8-featurescript-rendering) · [Данные](https://huggingface.co/datasets/VladPyatov/CADFS) |
| histcad | JSON-list истории по спецификации авторов. Эскизы, линии/дуги/окружности/эллипсы, ряд нативных связей, вытягивание, вращение, отдельные fillet/chamfer по точкам выбора. Точка возле нескольких рёбер даёт отказ. Fix и неизвестные связи не переносятся. [Статья HistCAD](https://arxiv.org/html/2602.19171v4) · [Спецификация](https://lubanopc.com/datasets?view=specification) |
| cadparser | JSON из архива, указанного в статье IJCAI. Читаются ExtrusionBoss, ExtrusionCut, Revolution и RevCut с поддерживаемыми контурами и пределами. Для версии данных явно задаются mm_per_unit и rotation_axes (rows или columns). STEP нужен отдельно. [Статья со ссылкой на данные](https://www.ijcai.org/proceedings/2023/0200.pdf) · [Авторский архив](https://drive.google.com/file/d/1CEgL22-dXunbmzAn5g2NetCwc1AFYiWk/view?usp=share_link) |
| whucad | HDF5, массив vec. Числовой декодер авторов привязан к хэшам трёх Git blobs. Поддерживаются линии/дуги/окружности, Ext/Pocket с OffsetLimit. Расширенные коды и выбор опор возвращают unsupported_vector_opcode или unsupported_feature_limit. Нужны mm_per_unit и STEP в той же системе координат. [WHUCAD](https://github.com/fazhihe/WHUCAD) |
| futurecad | Исходный history JSON или колонка history в Parquet. Обрабатываются известные сочетания sketch/extrude/revolve и fillet/chamfer/shell с CoM-ссылками. Нужен финальный эталон того же id. STEP промежуточного BRepGround-state или нормализованная PLY могут описывать другую геометрию. [Документация формата](https://github.com/JohanStackk/FutureCAD/blob/main/docs/dataset.md) |
| abc, nist | STEP или STP единичной детали. Импорт, повторный экспорт и сверка формы. В плане kind=reference_solid, у чертежа нет исходных эскизных размеров. ABC идёт в отдельный раздел эталонов, NIST — только test_only. Сборка, открывшаяся как CATProduct, даёт step_not_single_part. [ABC](https://deep-geometry.github.io/abc-dataset/) · [Тестовые модели NIST](https://www.nist.gov/services-resources/software/step-file-analyzer-and-viewer) |
| sldprtnet | Авторы описывают кодирование истории в TXT макросами SolidWorks 2025. Сырые SLDPRT и TXT помечаются skipped/no_json_history. Набор произвольных STEP, признаков или описаний не считается историей построения. Неизвестная схема извлечённой истории JSON даёт source_schema_unverified. [Репозиторий SldprtNet](https://github.com/anonymous22666aaai/SLDPRT-NET) |
| plan | Собственный JSON по plan.schema.json с отдельным эталонным STEP. Используется и синтетическим тестом приёмки. |

## Единицы и эталон

Если имеется авторский STEP, импорт указывает на него через reference. Для DeepCAD также реализован независимый геометрический replay в Open CASCADE непосредственно по исходному JSON. Он строит объём по наружным контурам и отверстиям и выполняет булеву последовательность отдельно от парсера плана. В meta.json такой эталон помечен independent_deepcad_replay. При неизвестном масштабе установите его один раз для конкретной версии данных после проверки известного размера. Пример из deploy:

    read -r -p 'Проверенный коэффициент мм на исходную единицу: ' MM
    OPTS=$(python3 -c 'import json,sys; print(json.dumps(dict(mm_per_unit=float(sys.argv[1]), reference_mode="independent_replay")))' "$MM")
    read -r -p 'Условия использования исходных данных: ' TERMS
    docker compose run --rm ingest manifest /sources/deepcad deepcad /data/deepcad.jsonl "$TERMS" train --suffix .json --options "$OPTS"
    docker compose run --rm ingest ingest /data/deepcad.jsonl --pilot pilot01

Для WHUCAD один раз подготовьте зафиксированный декодер с доступом к GitHub. Дальше разбор выполняется локально:

    docker compose run --rm --entrypoint python ingest -c "from farm.whu import prepare_decoder; prepare_decoder('/data/whu-decoder')"

Для NIST с плоскими STEP-файлами:

    docker compose run --rm ingest manifest /sources/nist nist /data/nist.jsonl "$TERMS" test_only --suffix .step .stp
    docker compose run --rm ingest ingest /data/nist.jsonl --pilot pilot01

Для CADParser передайте в --options JSON с обоими полями mm_per_unit и rotation_axes. Для CADFS с распакованными текстами используйте --suffix .fs и --refs с каталогом STEP. У каждой пары должны совпадать независимые имена модели и ревизия. При двух STEP с тем же именем импорт возвращает reference_ambiguous. Эталонными каталогами могут служить отдельно подготовленные авторские CAD-экспорты. Исходные сжатые архивы и .smt сами по себе не являются готовой парой для этого входа.

Для авторских CADFS JSON-массивов с cad_file_id и messages предусмотрено потоковое извлечение текста FeatureScript. Из deploy команда ниже отбирает 100 ID, пишет относительные пути на тексты, сохраняет полную численность массива и связывает STEP по идентификатору. Подготовку и импорт выполняйте с одинаковой точкой монтирования /sources:

    docker compose run --rm --entrypoint python ingest -m farm.cadfs_records /sources/cadfs/train.json /sources/cadfs/step /data/cadfs-pilot --license "$TERMS" --split train
    docker compose run --rm ingest ingest /data/cadfs-pilot/records.jsonl --pilot pilot01 --population /data/cadfs-pilot/population.json

## Zero-to-CAD и FutureCAD Parquet

Подготовку выполняйте на отдельной Linux-машине с Python 3.12 и Docker. Для Zero и reference, и trace запускаются без сети с read-only rootfs, отдельным UID, ограничениями CPU/RAM/PID/времени, временной файловой системой и одним монтируемым каталогом с исходником. Не передавайте контейнерам сокет Docker, полномочия координатора или ключи VEGA. Для чужого исполнимого кода оператор может использовать отдельную одноразовую VM. Сама программа датасета на Windows-агент или в API-сервис не попадает.

Из корня проекта:

    python3.12 -m venv .venv
    .venv/bin/python -m pip install -r requirements-ingest.txt
    docker build -f deploy/CadQuery.Dockerfile -t cadfarm-cq:1 .
    read -r -p 'Каталог одного авторского split с parquet-шардами: ' SHARDS
    read -r -p 'Новый выходной каталог для записей: ' OUT
    read -r -p 'Условия использования исходных данных: ' TERMS
    .venv/bin/python -m farm.parquet zero "$SHARDS" "$OUT" --count 100 --license "$TERMS" --split train

Для полного разбора укажите --count 0. Для другой переменной результата доступен --result-variable. Для FutureCAD замените zero на futurecad и передайте --reference-root с финальными файлами <id>.step. Параметр --id-column переопределяет имя колонки ID. Генератор считает полное число строк по метаданным Parquet и пишет population.json, отбирает ID до выполнения кода. Подготовленный каталог переносим целиком. Если каталог доступен координатору как /sources/prepared-zero, команды из deploy:

    docker compose run --rm ingest ingest /sources/prepared-zero/records.jsonl --pilot pilot01 --population /sources/prepared-zero/population.json
    docker compose run --rm ingest report pilot01 --hosts 20

## Отказ как результат компиляции

В БД доступны стабильные причины, подробности и журнал событий. Для разбора проблем пилота из deploy:

    docker compose exec db psql -U farm -d farm -c "SELECT dataset,item,reason,detail FROM jobs WHERE status='failed' ORDER BY id LIMIT 20"

reference_missing означает, что нечем проверить результат. source_unit_missing означает, что источник не задаёт требуемый коэффициент. unsupported_constraint, associative_support_unresolved, spline_basis_unsupported и другие причины указывают на конкретную непереносимую семантику. geometry_mismatch содержит численные отклонения. Для неподдерживаемой истории параметрический статус done не выдаётся. Матрица выше описывает код компилятора. Нативная приёмка каждого семейства операций проводится на Windows-станции.
