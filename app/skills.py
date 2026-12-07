import re
from unicodedata import normalize

SKILL_LABELS = {
    "sql": "SQL",
    "python": "Python",
    "excel": "Excel",
    "power_bi": "Power BI",
    "tableau": "Tableau",
    "datalens": "DataLens",
    "pandas": "pandas",
    "clickhouse": "ClickHouse",
    "postgresql": "PostgreSQL",
    "a_b_testing": "A/B-тесты",
}

SKILL_PATTERNS = {
    "sql": r"\bsql\b",
    "python": r"\bpython\b",
    "excel": r"\bexcel\b",
    "power_bi": r"\bpower[\s-]*bi\b",
    "tableau": r"\btableau\b",
    "datalens": r"\bdata[\s-]*lens\b",
    "pandas": r"\bpandas\b",
    "clickhouse": r"\bclickhouse\b",
    "postgresql": r"\bpostgres(?:ql)?\b",
    "a_b_testing": r"\b[aа]\s*[/‐‑–-]\s*[bбв]\s*[- ]?\s*(?:тест\w*|tests?|testing)\b",
}

INTERNSHIP_SKILL_LABELS = SKILL_LABELS | {
    "go": "Go",
    "cpp": "C++",
    "git": "Git",
    "http_rest": "HTTP / REST",
    "grpc": "gRPC",
    "relational_databases": "Реляционные базы данных",
    "client_server": "Клиент-серверная архитектура",
    "microservices": "Микросервисы",
    "monolith": "Монолитная архитектура",
    "clean_code": "Чистый код",
    "design_patterns": "Паттерны проектирования",
    "docker": "Docker",
    "kubernetes": "Kubernetes",
    "linux": "Linux",
    "redis": "Redis",
    "kafka": "Kafka",
    "algorithms": "Алгоритмы и структуры данных",
    "numpy": "NumPy",
    "scikit_learn": "scikit-learn",
    "pytorch": "PyTorch",
    "tensorflow": "TensorFlow",
    "catboost": "CatBoost",
    "gradient_boosting": "Градиентный бустинг",
    "machine_learning": "Машинное обучение",
    "deep_learning": "Глубокое обучение",
    "math": "Математика",
    "statistics": "Статистика",
    "probability": "Теория вероятностей",
    "ml_metrics": "Метрики ML",
    "cross_validation": "Кросс-валидация",
    "nlp": "NLP",
    "computer_vision": "Компьютерное зрение",
    "spark": "Apache Spark",
    "anomaly_detection": "Поиск аномалий",
    "class_imbalance": "Дисбаланс классов",
    "discrete_optimization": "Дискретная оптимизация",
    "recsys": "Рекомендательные системы",
}

INTERNSHIP_SKILL_PATTERNS = SKILL_PATTERNS | {
    "go": (
        r"\bgolang\b|(?<!яндекс )(?<!yandex )\b(?-i:Go|GO)\b"
        r"(?!\s+(?:to|back|ahead|through|with|home|over|live|into)\b)"
        r"|(?<!яндекс )(?<!yandex )\bgo\b(?=\s*[,;/]|[\s-]+(?:backend\b|разработ\w*))"
    ),
    "cpp": r"(?<!\w)[cс]\+\+(?!\w)|\bcpp\b",
    "git": r"\bgit\b",
    "http_rest": r"\bhttps?(?!://)\b|\b(?-i:REST)\b|\brest(?:ful|[ -]?api)\b",
    "grpc": r"\bgrpc\b",
    "relational_databases": r"\bреляционн\w* баз\w* данных\b|\brelational databases?\b",
    "client_server": r"\bклиент[- ]сервер\w*\b|\bclient[- ]server\b",
    "microservices": r"\bмикросервис\w*\b|\bmicroservices?\b",
    "monolith": r"\bмонолит\w*\b|\bmonolith\w*\b",
    "clean_code": r"\bчист\w* код\w*\b|\bclean code\b",
    "design_patterns": r"\b(?:паттерн|шаблон)\w* проектировани\w*\b|\bdesign patterns?\b",
    "docker": r"\bdocker\b",
    "kubernetes": r"\b(?:kubernetes|k8s)\b",
    "linux": r"\blinux\b",
    "redis": r"\bredis\b",
    "kafka": r"\bkafka\b",
    "algorithms": r"\bалгоритм\w*\b|\bструктур\w* данных\b|\balgorithms?\b",
    "numpy": r"\bnumpy\b",
    "scikit_learn": r"\b(?:scikit[- ]learn|sklearn)\b",
    "pytorch": r"\bpy\s?torch\b",
    "tensorflow": r"\btensor\s?flow\b",
    "catboost": r"\bcatboost\b",
    "gradient_boosting": r"\bградиентн\w* бустинг\w*\b|\bgradient boosting\b",
    "machine_learning": r"\bмашинн\w* обучен\w*\b|\bmachine learning\b|\b(?-i:ML)\b",
    "deep_learning": r"\bглубок\w* обучен\w*\b|\bdeep learning\b|\b(?-i:DL)\b",
    "math": r"\bматематик\w*\b|\bmathematics\b",
    "statistics": r"\bстатистик\w*\b|\bstatistics\b",
    "probability": r"\bтеори\w* вероятност\w*\b|\bprobability theory\b",
    "ml_metrics": r"\bметрик\w* (?:ml|качества)\b|\b(?:roc[- ]?auc|pr[- ]?auc|f1[- ]?score)\b",
    "cross_validation": r"\bкросс[- ]валидац\w*\b|\bcross[- ]validation\b",
    "nlp": r"\bnlp\b|\bобработк\w* естественн\w* язык\w*\b",
    "computer_vision": r"\bcomputer vision\b|\bкомпьютерн\w* зрени\w*\b",
    "spark": r"\b(?:apache )?spark\b|\bpyspark\b",
    "anomaly_detection": r"\bпоиск\w* аномали\w*\b|\banomaly detection\b",
    "class_imbalance": r"\b(?:несбалансированн\w* класс\w*|дисбаланс\w* класс\w*)\b|\bclass imbalance\b",
    "discrete_optimization": r"\bдискретн\w* оптимизаци\w*\b|\bdiscrete optimization\b",
    "recsys": r"\bрекомендательн\w* систем\w*\b|\brecsys\b|\brecommender systems?\b",
}


def mentioned_skills(text: str, *, internship: bool = False) -> list[str]:
    normalized = normalize("NFKC", text)
    patterns = INTERNSHIP_SKILL_PATTERNS if internship else SKILL_PATTERNS
    return [
        skill
        for skill, pattern in patterns.items()
        if re.search(pattern, normalized, re.IGNORECASE)
    ]
