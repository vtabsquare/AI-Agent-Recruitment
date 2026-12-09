"""Realistic, role-specific technical interview questions and natural reference answers.

Provides company-style interview questions across 5 categories:
  - Technical Knowledge
  - Practical Coding
  - Real-Time Scenario
  - Project-Based
  - Problem-Solving

Each item includes a natural, descriptive 50-120 word reference answer (Direct Answer,
How It Works, and Practical Example / Troubleshooting / Code where appropriate) plus
concise expected key points for semantic AI evaluation.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RealisticQA:
    question: str
    answer: str
    key_points: tuple[str, ...]
    difficulty: str  # BASIC | INTERMEDIATE | ADVANCED
    category: str    # Technical Knowledge | Practical Coding | Real-Time Scenario | Project-Based | Problem-Solving
    bank_type: str   # STANDARD | PRACTICAL
    skill: str


def _qa(
    q: str,
    a: str,
    kps: list[str] | tuple[str, ...],
    *,
    diff: str = "INTERMEDIATE",
    cat: str = "Technical Knowledge",
    skill: str = "General",
) -> RealisticQA:
    btype = "PRACTICAL" if cat in {"Real-Time Scenario", "Project-Based", "Problem-Solving"} else "STANDARD"
    return RealisticQA(
        question=q.strip(),
        answer=a.strip(),
        key_points=tuple(kps),
        difficulty=diff,
        category=cat,
        bank_type=btype,
        skill=skill,
    )


# --------------------------------------------------------------------------- Python Developer
PYTHON_QA: list[RealisticQA] = [
    _qa(
        "What is the difference between a list and a tuple in Python? When would you use each one in a real project?",
        "A list is mutable, which means we can add, remove, or modify its elements after creation. A tuple is immutable, so its elements cannot be changed once created. Because tuples are fixed in size, Python can allocate them slightly more efficiently and they can be used as dictionary keys when their contents are hashable. In a real project, I use a list for dynamic collections like user records or API results, and a tuple for fixed values such as coordinates, RGB colors, or constant configuration.",
        ["list is mutable and elements can be changed", "tuple is immutable and cannot be modified", "list for dynamic collections like records", "tuple for fixed constants or dictionary keys"],
        diff="BASIC", cat="Technical Knowledge", skill="Python",
    ),
    _qa(
        "How does Django handle database operations, and what is the purpose of Django ORM?",
        "Django ORM allows developers to interact with relational databases using Python classes and methods instead of writing raw SQL queries manually. Each model class maps to a database table, and model instances represent rows. For example, we can create, filter, update, and delete employee records using Model.objects.filter() or .save(). Django ORM translates those calls into parameterized SQL queries, which keeps code maintainable, reduces repetitive SQL, and protects against SQL injection.",
        ["interact with database using Python models instead of raw SQL", "models map to tables and instances to rows", "supports CRUD via QuerySet methods", "uses parameterized SQL preventing SQL injection"],
        diff="BASIC", cat="Technical Knowledge", skill="Django",
    ),
    _qa(
        "Suppose a Django API takes too much time to return employee records when the database contains thousands of records. How would you identify and improve the performance issue?",
        "First, I would inspect the executed SQL queries using Django Debug Toolbar or query logging to check for N+1 query problems or missing indexes. Then I would use select_related() for foreign-key joins and prefetch_related() for many-to-many or reverse relations to cut down round-trips. I would also add database pagination so the API returns 25 or 50 records per page instead of thousands at once, and verify response time after each change.",
        ["inspect SQL queries with Debug Toolbar or query logging", "fix N+1 queries using select_related and prefetch_related", "add pagination instead of returning all records", "add indexes and measure response time"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="Django",
    ),
    _qa(
        "Explain Python's Global Interpreter Lock (GIL) and how it affects CPU-bound vs I/O-bound workloads.",
        "The GIL is a mutex in CPython that allows only one thread to execute Python bytecode at a time inside a single process. For I/O-bound tasks like calling external APIs or querying a database, threads still help because the GIL is released while waiting for network or disk I/O, and asyncio works well too. For CPU-bound tasks like image processing or heavy math, threads do not give true parallelism, so we use multiprocessing or native C extensions instead.",
        ["GIL allows one thread to execute Python bytecode at a time", "I/O-bound tasks benefit from threading or asyncio", "CPU-bound tasks should use multiprocessing or C extensions"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Python",
    ),
    _qa(
        "What is a Python decorator, and how would you use one in a backend service?",
        "A decorator is a function that wraps another function or method to add behavior before or after it runs without modifying its source code. In Python, functions are first-class objects, so a decorator accepts a function, defines an inner wrapper (usually with functools.wraps to preserve metadata), and returns it. In a backend project, decorators are commonly used for authentication checks, caching responses, measuring execution time, or retrying failed calls.",
        ["wraps a function to extend behavior without modifying its code", "uses inner wrapper and functools.wraps", "common uses include auth, logging, caching, or timing"],
        diff="BASIC", cat="Technical Knowledge", skill="Python",
    ),
    _qa(
        "Write a Python function to find the first non-repeating character in a string and explain its time complexity.",
        "We can count character frequencies in one pass using collections.Counter, then scan the string a second time to return the first character with count 1:\n\ndef first_unique(s: str) -> str | None:\n    counts = Counter(s)\n    for ch in s:\n        if counts[ch] == 1:\n            return ch\n    return None\n\nFor example, 'aabbcde' returns 'c'. Both passes are linear, so time complexity is O(n) and space complexity is O(k) for unique characters.",
        ["two-pass approach using Counter or dictionary", "returns first character with count 1", "O(n) time complexity"],
        diff="BASIC", cat="Practical Coding", skill="Python",
    ),
    _qa(
        "How does FastAPI validate request payloads and generate API documentation automatically?",
        "FastAPI uses Python type hints combined with Pydantic models to validate incoming JSON bodies, query parameters, and path parameters at runtime. When a request arrives, FastAPI parses the data into the Pydantic schema; if a required field is missing or has the wrong type, it automatically returns a clear 422 Unprocessable Entity error. From those same type annotations, FastAPI generates an OpenAPI schema and interactive Swagger UI documentation.",
        ["uses Python type hints and Pydantic models", "validates request data automatically and returns 422 on errors", "auto-generates OpenAPI and Swagger UI docs"],
        diff="BASIC", cat="Technical Knowledge", skill="FastAPI",
    ),
    _qa(
        "Explain the difference between synchronous and asynchronous endpoints in FastAPI, and a common mistake that blocks the event loop.",
        "Asynchronous endpoints declared with async def run on the asyncio event loop and can pause at await calls (such as async database or HTTP requests) to serve other users concurrently. Standard def endpoints run in a threadpool. A common mistake is calling blocking I/O—like requests.get() or time.sleep()—inside an async def route, which freezes the entire event loop for all concurrent requests. Instead, use httpx.AsyncClient or an async driver.",
        ["async def runs on event loop and yields at await", "sync def runs in a worker threadpool", "blocking calls like requests.get inside async def freeze the event loop"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="FastAPI",
    ),
    _qa(
        "What is the difference between a shallow copy and a deep copy in Python, and when can shallow copying cause a bug?",
        "A shallow copy (copy.copy or list.copy) creates a new outer container, but the elements inside still reference the same nested objects as the original. A deep copy (copy.deepcopy) recursively duplicates both the container and all nested objects inside it. Shallow copying causes subtle bugs when you copy a list of dictionaries or nested lists and mutate an inner value—changing the copy silently mutates the original data as well.",
        ["shallow copy duplicates outer container only, sharing nested references", "deep copy recursively copies all nested objects", "mutating nested objects in a shallow copy mutates the original"],
        diff="BASIC", cat="Technical Knowledge", skill="Python",
    ),
    _qa(
        "How do Python generators work, and why are they useful when processing large files or database exports?",
        "A generator is a function that uses yield instead of return to produce values lazily one at a time, pausing its execution state between calls. Unlike building a full list in memory, a generator only holds the current item in memory. For example, when exporting 500,000 database rows to a CSV or reading a multi-gigabyte log file line by line, using a generator keeps memory usage flat and prevents out-of-memory crashes.",
        ["uses yield to produce items lazily one at a time", "saves memory compared to loading a full list", "ideal for streaming large files or exports"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Python",
    ),
    _qa(
        "In a Python API, users occasionally receive duplicate charges or duplicate records when they double-click Submit. How would you prevent this?",
        "To prevent duplicate writes, I would implement idempotency on the backend. The client sends a unique Idempotency-Key header per user action. On the server, we store the key in Redis or a database table with a unique constraint; if the same key arrives again, we return the previously saved response instead of creating a new record. On the database side, adding unique constraints on natural keys (like order_reference) provides a final safety net.",
        ["require an idempotency key from the client", "check and store key in Redis or DB with unique constraint", "return cached response on retries instead of re-executing"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="REST APIs",
    ),
    _qa(
        "How do you structure unit and integration tests using pytest, and how do you isolate external APIs or databases?",
        "In pytest, I keep unit tests fast and isolated by mocking external HTTP calls or email providers using monkeypatch or unittest.mock, while testing core business logic directly. For integration tests, I use pytest fixtures with a temporary SQLite or test PostgreSQL database that rolls back or resets between tests so tests never depend on each other. Parameterized tests (@pytest.mark.parametrize) help cover edge cases cleanly without duplicating test code.",
        ["use fixtures for reusable setup and teardown", "mock external APIs with monkeypatch or unittest.mock", "use isolated test DB for integration tests", "use parametrize for edge cases"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="pytest",
    ),
    _qa(
        "Walk through a backend Python project you built. What architectural choices did you make and what was the hardest bug you solved?",
        "A strong answer describes the business problem, the tech stack (such as Django/FastAPI, PostgreSQL, Redis/Celery), and clear separation between API routes, service logic, and database models. The candidate should explain a concrete trade-off—such as choosing background queues for slow tasks or indexing a slow query—and walk through how they reproduced, diagnosed with logs/metrics, fixed, and added a regression test for a real production bug.",
        ["clear project context and architecture layers", "specific technical trade-off justified", "concrete bug diagnosed with logs or metrics and fixed with test"],
        diff="INTERMEDIATE", cat="Project-Based", skill="Backend Development",
    ),
    _qa(
        "A Python worker's memory usage keeps growing over several hours until the container is killed with OOMKilled. How do you debug and fix it?",
        "First, I would reproduce the workload locally or in staging and inspect memory growth using tracemalloc or objgraph to see which object types or call sites are retaining references. Common culprits in Python are unbounded in-memory caches, global lists appending per request, or ORM query sets holding all rows instead of streaming/chunking. Fixing it usually involves bounding caches with LRU/TTL, calling gc/clearing references, or processing batches in chunks.",
        ["profile memory growth with tracemalloc or memory profiler", "check unbounded caches, global state, or large ORM loads", "apply bounded LRU/TTL caches or chunked processing"],
        diff="ADVANCED", cat="Problem-Solving", skill="Python",
    ),
    _qa(
        "How do you manage database schema migrations safely in a live Python/Django or Alembic production environment?",
        "I keep migrations backward-compatible so the running application does not break during deployment. First, I run additive changes (like adding a nullable column or new table) before deploying code that uses them, and avoid locking large tables with heavy updates in a single transaction. If a column must be renamed or dropped, I deploy in two phases: stop reading/writing the old column in code first, then drop it in a later migration.",
        ["make additive backward-compatible migrations first", "avoid long table locks on production tables", "use multi-step deploy before dropping or renaming columns"],
        diff="ADVANCED", cat="Real-Time Scenario", skill="PostgreSQL",
    ),
    _qa(
        "What is the difference between Django and Flask, and when would you choose each?",
        "Django is a batteries-included framework providing an ORM, admin panel, authentication, and migrations out of the box, which speeds up standard full-featured web apps. Flask is a lightweight microframework that gives you routing and request handling while letting you pick your own ORM and libraries. I choose Django for structured CRUD/admin backends and Flask or FastAPI for smaller microservices.",
        ["Django is batteries-included with ORM and admin", "Flask is lightweight and flexible", "choose based on project size and microservice needs"],
        diff="BASIC", cat="Technical Knowledge", skill="Django",
    ),
    _qa(
        "How do you handle exceptions and custom error responses cleanly in a Python REST API?",
        "I catch specific expected exceptions rather than bare except blocks, log the unexpected stack trace on the server, and return clean JSON error payloads with proper HTTP status codes (400 for validation, 404 for missing resources, 500 for internal errors). Defining custom domain exception classes mapped in a central exception handler keeps route code clean and prevents leaking internal details.",
        ["catch specific exceptions instead of bare except", "log server tracebacks and return clean JSON errors with HTTP codes", "use centralized exception handlers"],
        diff="BASIC", cat="Technical Knowledge", skill="Python",
    ),
    _qa(
        "Explain *args and **kwargs in Python and give a practical use case.",
        "*args collects extra positional arguments into a tuple, and **kwargs collects extra keyword arguments into a dictionary. They are useful when writing flexible wrapper functions, decorators, or subclass methods that forward optional parameters to an underlying library or API without hardcoding every parameter name.",
        ["*args captures positional arguments as a tuple", "**kwargs captures keyword arguments as a dict", "used in decorators and wrapper functions"],
        diff="BASIC", cat="Technical Knowledge", skill="Python",
    ),
]


# --------------------------------------------------------------------------- Java Developer
JAVA_QA: list[RealisticQA] = [
    _qa(
        "What is the difference between HashMap and ConcurrentHashMap in Java, and when would you use each?",
        "HashMap is not thread-safe, so concurrent modifications from multiple threads can cause data corruption or inconsistent reads. ConcurrentHashMap is thread-safe and allows concurrent reads and partitioned/CAS-based updates without locking the entire map, unlike Hashtable or Collections.synchronizedMap. In a single-threaded method or local scope, HashMap is faster and simpler; for shared caches or in-memory state accessed by multiple request threads, ConcurrentHashMap is the right choice.",
        ["HashMap is not thread-safe", "ConcurrentHashMap provides thread safety with fine-grained locking/CAS", "use HashMap locally and ConcurrentHashMap for shared concurrent state"],
        diff="BASIC", cat="Technical Knowledge", skill="Java",
    ),
    _qa(
        "Explain the difference between an interface and an abstract class in Java.",
        "An interface defines a contract of methods (plus default and static methods since Java 8) that unrelated classes can implement, and a class can implement multiple interfaces. An abstract class can hold shared state (instance fields), constructors, and both abstract and concrete methods, and a class can extend only one abstract class. Use an interface to define a capability like PaymentGateway, and an abstract class when subclasses share common fields and base behavior.",
        ["class can implement multiple interfaces but extend one abstract class", "abstract class can have instance fields and constructors", "interface defines capability contracts"],
        diff="BASIC", cat="Technical Knowledge", skill="OOP",
    ),
    _qa(
        "How does Spring Boot auto-configuration work, and what does @SpringBootApplication do?",
        "@SpringBootApplication is a convenience annotation combining @Configuration, @EnableAutoConfiguration, and @ComponentScan. Auto-configuration inspects the libraries on the classpath (for example, Spring Web and Jackson or PostgreSQL JDBC) and automatically registers sensible default beans unless you define your own. For instance, adding spring-boot-starter-web automatically configures an embedded Tomcat server and DispatcherServlet with minimal boilerplate.",
        ["combines @Configuration, @EnableAutoConfiguration, and @ComponentScan", "inspects classpath dependencies to register default beans", "allows overriding defaults with custom beans"],
        diff="BASIC", cat="Technical Knowledge", skill="Spring Boot",
    ),
    _qa(
        "In Spring Data JPA / Hibernate, what is the N+1 query problem and how do you solve it?",
        "The N+1 problem happens when you fetch N parent entities (1 query) and then Hibernate fires an extra SQL query for each parent's lazy-loaded child collection (N queries), slowing down the endpoint dramatically. You can detect it by enabling SQL logging or Hibernate statistics. To fix it, use a JPQL JOIN FETCH query, @EntityGraph, or a DTO projection so the needed parent and child data load in a single query.",
        ["1 query for parents plus N lazy queries for children", "detect via SQL logging or Hibernate stats", "solve with JOIN FETCH, @EntityGraph, or DTO projections"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="Spring Boot",
    ),
    _qa(
        "Write a Java method using Streams or a Map to group a list of Employee objects by department and count how many are in each department.",
        "Using Java Streams and Collectors.groupingBy:\n\nMap<String, Long> counts = employees.stream()\n    .collect(Collectors.groupingBy(Employee::getDepartment, Collectors.counting()));\n\nThis iterates over the list once in O(n) time, uses the department name as the map key, and counts employees per department cleanly without manual loops or null checks on map buckets.",
        ["use Collectors.groupingBy with Collectors.counting", "produces Map<String, Long> in O(n) time"],
        diff="INTERMEDIATE", cat="Practical Coding", skill="Java",
    ),
    _qa(
        "How does Java's Garbage Collector work at a high level, and how would you investigate a OutOfMemoryError in production?",
        "Java's GC automatically reclaims heap objects that are no longer reachable from GC roots, typically dividing the heap into Young Generation (short-lived objects) and Old Generation (long-lived objects). If a Spring Boot service throws OutOfMemoryError, I would capture a heap dump (-XX:+HeapDumpOnOutOfMemoryError) and inspect dominator trees in Eclipse MAT or VisualVM to find what is holding references—often unbounded caches, unclosed streams, or huge result sets.",
        ["GC reclaims unreachable objects across Young and Old generations", "capture heap dump with HeapDumpOnOutOfMemoryError", "analyze retained objects in Eclipse MAT or VisualVM"],
        diff="ADVANCED", cat="Problem-Solving", skill="Java",
    ),
    _qa(
        "How do you handle global exceptions and return consistent error responses in a Spring Boot REST API?",
        "I use a @RestControllerAdvice class with @ExceptionHandler methods for specific exceptions (such as ResourceNotFoundException returning 404 or MethodArgumentNotValidException returning 400). Each handler builds a consistent JSON error payload containing timestamp, status, message, and field errors, keeping controllers clean and avoiding leaked stack traces to clients.",
        ["use @RestControllerAdvice and @ExceptionHandler", "map domain/validation exceptions to proper HTTP status codes", "return structured error JSON without stack traces"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="REST APIs",
    ),
    _qa(
        "Explain how @Transactional works in Spring, and why calling a @Transactional method from inside the same class might not start a transaction.",
        "Spring implements @Transactional using AOP proxies around the bean. When an external caller invokes the method, the proxy intercepts it, starts a transaction, and commits or rolls back on runtime exceptions. If one method inside the same class calls another @Transactional method via this.method(), the call bypasses the proxy completely, so no transaction is created. Moving the method to another bean or restructuring the service boundary fixes it.",
        ["Spring uses AOP proxy around beans for @Transactional", "self-invocation via this bypasses the proxy", "move method to separate service bean to trigger proxy"],
        diff="ADVANCED", cat="Real-Time Scenario", skill="Spring Boot",
    ),
]


# --------------------------------------------------------------------------- Data Analyst / Power BI / SQL
DATA_ANALYST_QA: list[RealisticQA] = [
    _qa(
        "A sales dashboard shows a sudden decrease in monthly revenue. How would you investigate the issue?",
        "First, I would validate the source data to make sure there are no missing, delayed, or duplicate records or broken ETL refreshes. Then I would compare the current month's revenue with previous months and break it down by product, region, and customer segment. I would also check whether the drop comes from fewer orders, lower average order value, or higher refunds/discounts, and present the root cause and business impact clearly on the dashboard.",
        ["validate source data and refresh completeness", "compare month-over-month by product, region, and segment", "check order volume vs average order value vs refunds", "communicate findings and business impact"],
        diff="BASIC", cat="Real-Time Scenario", skill="Business Intelligence",
    ),
    _qa(
        "What is the difference between INNER JOIN, LEFT JOIN, and FULL OUTER JOIN in SQL? Give a practical example.",
        "An INNER JOIN returns only rows that have matching keys in both tables. A LEFT JOIN returns all rows from the left table and matching rows from the right table, filling unmatched right columns with NULL. A FULL OUTER JOIN returns all rows from both tables with NULLs where there is no match. For example, to list all customers including those who have never placed an order, use Customers LEFT JOIN Orders and filter WHERE Orders.id IS NULL.",
        ["INNER JOIN returns only matching rows", "LEFT JOIN keeps all left rows and fills NULLs for non-matches", "FULL OUTER JOIN keeps all rows from both sides", "practical example like customers without orders"],
        diff="BASIC", cat="Technical Knowledge", skill="SQL",
    ),
    _qa(
        "What is the difference between WHERE and HAVING in SQL?",
        "WHERE filters individual rows before any grouping or aggregation happens, so it cannot reference aggregate functions like SUM() or COUNT(). HAVING filters groups after GROUP BY has been computed. For example, in a sales query, you use WHERE order_date >= '2026-01-01' to filter rows first, then GROUP BY customer_id, and finally HAVING SUM(amount) > 10000 to keep only high-value customers.",
        ["WHERE filters individual rows before GROUP BY", "HAVING filters aggregated groups after GROUP BY", "HAVING can use aggregate functions like SUM or COUNT"],
        diff="BASIC", cat="Technical Knowledge", skill="SQL",
    ),
    _qa(
        "Write a SQL query to find the top 3 highest-paid employees in each department.",
        "We can use the DENSE_RANK() (or ROW_NUMBER()) window function partitioned by department:\n\nWITH ranked AS (\n  SELECT name, department, salary,\n         DENSE_RANK() OVER (PARTITION BY department ORDER BY salary DESC) AS rnk\n  FROM employees\n)\nSELECT name, department, salary\nFROM ranked\nWHERE rnk <= 3;\n\nUsing DENSE_RANK() ensures ties for 3rd place are included fairly, and PARTITION BY department resets the ranking per department.",
        ["use window function DENSE_RANK or RANK or ROW_NUMBER", "PARTITION BY department ORDER BY salary DESC", "filter outer query or CTE where rank <= 3"],
        diff="INTERMEDIATE", cat="Practical Coding", skill="SQL",
    ),
    _qa(
        "In Power BI, explain the difference between a Calculated Column and a Measure, and when to use each.",
        "A Calculated Column is evaluated row by row during data refresh and physically stored in the model, consuming RAM. It is useful for slicing or categorizing rows (such as creating an Age Group bucket). A Measure is evaluated dynamically at query time based on the user's current filter context (slicers, rows, visuals) and does not bloat model memory. Aggregations like Total Revenue, YoY Growth %, or Profit Margin should always be written as Measures.",
        ["Calculated Column is computed at refresh per row and stored in RAM", "Measure is computed dynamically at query time using filter context", "use columns for slicers/categories and measures for aggregations"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Power BI",
    ),
    _qa(
        "Explain how CALCULATE() works in DAX and the difference between row context and filter context.",
        "Row context means evaluating a formula one row at a time, such as inside a calculated column or an iterator like SUMX(). Filter context is the set of active filters applied by report slicers, visual axes, and relationships. CALCULATE() is the only DAX function that can modify filter context—it takes an expression and one or more filter arguments, overrides or adds filters, and evaluates the expression under that new context (for example, CALCULATE([Total Sales], Region = \"South\")).",
        ["row context evaluates row by row", "filter context is active filters from slicers/visuals", "CALCULATE modifies filter context to evaluate an expression"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="DAX",
    ),
    _qa(
        "A Power BI report is taking 20+ seconds to load visuals for users. How do you diagnose and optimize it?",
        "First, I use Power BI Performance Analyzer to see whether the bottleneck is DAX query time, visual rendering, or DirectQuery source latency. Then I check the data model: convert flat wide tables into a clean Star Schema, remove unused high-cardinality columns, replace complex bi-directional relationships, and optimize slow DAX measures (avoiding FILTER over entire large tables when simple column filters work). Reducing visuals per page also cuts rendering overhead.",
        ["use Performance Analyzer to separate DAX, visual, and query time", "enforce Star Schema and remove unused high-cardinality columns", "simplify DAX measures and avoid unnecessary bi-directional filters"],
        diff="ADVANCED", cat="Real-Time Scenario", skill="Power BI",
    ),
    _qa(
        "In Excel, why is XLOOKUP preferred over VLOOKUP, and how do you handle missing lookup values cleanly?",
        "VLOOKUP only searches from left to right, breaks if columns are inserted because it relies on a hardcoded column index number, and defaults to approximate match if you forget FALSE. XLOOKUP can look up in any direction (left or right), references return columns directly so inserting columns does not break it, defaults to exact match, and includes a built-in if_not_found argument (for example, \"Not Found\") without needing an extra IFERROR wrapper.",
        ["XLOOKUP searches left or right unlike VLOOKUP", "does not break when columns are inserted", "defaults to exact match and has built-in if_not_found"],
        diff="BASIC", cat="Technical Knowledge", skill="Advanced Excel",
    ),
    _qa(
        "You receive a messy CSV dataset with duplicate customer IDs, inconsistent date formats, and missing revenue values. Walk through how you clean it in Pandas or Power Query.",
        "First, I profile the dataset (row counts, nulls, data types, and duplicate keys) to understand what is broken. I standardize date strings using pd.to_datetime(..., errors='coerce') and inspect invalid rows. For duplicate customer IDs, I check whether they are exact duplicates (drop_duplicates) or multiple valid transactions that should be aggregated or deduplicated by latest timestamp. For missing revenue, I check with business logic whether to impute 0, exclude cancelled orders, or flag for review—never blindly drop data.",
        ["profile nulls, data types, and duplicate keys first", "parse dates consistently and inspect invalid values", "deduplicate carefully by business rule/timestamp", "handle missing values based on domain rules"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="Data Cleaning",
    ),
    _qa(
        "How do you choose the right chart type when presenting KPIs and trends to non-technical business stakeholders?",
        "I match the visual to the question the stakeholder needs answered. Line charts work best for trends over time, bar or column charts compare categories cleanly, and KPI cards highlight headline totals with YoY or target variance. I avoid pie charts with many slices or 3D charts that distort proportions, keep color palettes consistent (highlighting exceptions), and include clear titles and units so stakeholders read the insight in seconds.",
        ["line chart for time trends, bar chart for category comparison, cards for KPIs", "avoid cluttered pie charts or 3D visuals", "use clear titles, units, and purposeful color"],
        diff="BASIC", cat="Technical Knowledge", skill="Data Visualization",
    ),
    _qa(
        "Walk through an analytics dashboard or reporting project you delivered end-to-end. How did stakeholders use it to make a decision?",
        "A strong answer covers the business question, the data sources integrated (SQL/Excel/APIs), how data was cleaned and modeled, the key metrics/KPIs defined with stakeholders, and a concrete decision or business outcome—such as identifying regional churn, cutting stockouts, or improving campaign ROI.",
        ["business question and data sources", "cleaning, modeling, and KPI definitions", "concrete business decision or measurable impact"],
        diff="INTERMEDIATE", cat="Project-Based", skill="Data Analytics",
    ),
    _qa(
        "A SQL query joins two tables (Orders and Order_Items), and suddenly your total revenue metric doubles compared to the finance report. What happened and how do you fix it?",
        "This is a classic fan-out (one-to-many join) bug: when an order has 3 line items, joining Orders to Order_Items repeats the order-level total 3 times, inflating SUM(orders.total_amount). To fix it, aggregate at the proper grain—either sum item-level amounts (quantity * unit_price) from Order_Items, or pre-aggregate Order_Items in a CTE before joining to Orders, and always validate totals against a trusted baseline.",
        ["one-to-many join duplicates parent order totals", "aggregate at the right grain or pre-aggregate in a CTE", "validate totals against finance/source baseline"],
        diff="INTERMEDIATE", cat="Problem-Solving", skill="SQL",
    ),
    _qa(
        "What is the difference between UNION and UNION ALL in SQL?",
        "UNION combines result sets from two queries and removes duplicate rows by sorting or hashing, which adds extra compute cost. UNION ALL combines all rows directly without removing duplicates, making it much faster. I use UNION ALL whenever duplicates are impossible or desired, and UNION only when deduplication is explicitly required.",
        ["UNION removes duplicates and is slower", "UNION ALL keeps all rows without sorting", "prefer UNION ALL when deduplication is unnecessary"],
        diff="BASIC", cat="Technical Knowledge", skill="SQL",
    ),
    _qa(
        "Explain the difference between a Star Schema and a Snowflake Schema in Power BI data modeling.",
        "A Star Schema has a central fact table connected directly to denormalized dimension tables via one-to-many relationships, which gives fast DAX queries and simple relationships. A Snowflake Schema normalizes dimension tables into sub-tables, adding extra joins and complexity. Power BI best practices strongly favor a Star Schema for performance and clarity.",
        ["Star Schema connects fact table directly to denormalized dimensions", "Snowflake normalizes dimensions into extra tables", "Star Schema performs better in Power BI"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Power BI",
    ),
    _qa(
        "In Pandas, how do you handle missing values (NaN) vs outliers before building a report?",
        "First I quantify missingness per column with df.isna().sum() and inspect whether values are missing randomly or due to a business rule (like unshipped orders). Numeric gaps may be imputed with median/0 or kept as null depending on KPI impact. For outliers, I use IQR or domain bounds to verify whether they are data entry errors or genuine large enterprise sales before capping or flagging them.",
        ["inspect missingness counts and root cause", "impute or exclude based on KPI rules", "verify outliers with IQR or domain bounds before adjusting"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Pandas",
    ),
    _qa(
        "What is a CTE (Common Table Expression) in SQL, and why use it instead of deeply nested subqueries?",
        "A CTE is a temporary named result set defined with WITH at the top of a SQL query. Unlike deeply nested subqueries, CTEs break complex transformations into readable, top-to-bottom logical steps, can be referenced multiple times in the main query, and support recursive hierarchies like org charts.",
        ["defined with WITH as a named temporary result set", "improves readability over nested subqueries", "supports reuse and recursive queries"],
        diff="BASIC", cat="Technical Knowledge", skill="SQL",
    ),
]


# --------------------------------------------------------------------------- Data Engineer
DATA_ENGINEER_QA: list[RealisticQA] = [
    _qa(
        "Explain the difference between ETL and ELT, and when you would choose one over the other.",
        "In ETL (Extract, Transform, Load), data is cleaned and transformed on a separate processing server before being loaded into the target warehouse—useful when dealing with strict PII masking before storage or legacy warehouses with limited compute. In ELT (Extract, Load, Transform), raw data is loaded straight into a modern cloud warehouse (like Snowflake, BigQuery, or Databricks) and transformed inside using SQL or Spark, taking advantage of cheap storage and elastic cloud compute.",
        ["ETL transforms before loading; ELT loads raw first then transforms in warehouse", "ETL fits pre-load PII masking or legacy targets", "ELT leverages cloud warehouse elastic compute"],
        diff="BASIC", cat="Technical Knowledge", skill="ETL / ELT",
    ),
    _qa(
        "In Apache Spark, what is the difference between a narrow transformation and a wide transformation, and why does it matter?",
        "A narrow transformation (like map or filter) computes each output partition from a single input partition without moving data across the network. A wide transformation (like groupBy, join, or distinct) requires a shuffle across executors over the network and disk. Wide transformations are expensive and create stage boundaries, so minimizing unnecessary shuffles—for example by filtering early or using broadcast joins for small lookup tables—greatly speeds up Spark jobs.",
        ["narrow transformations stay within one partition without shuffle", "wide transformations trigger network/disk shuffle across partitions", "minimize shuffles by filtering early or using broadcast joins"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Apache Spark",
    ),
    _qa(
        "A PySpark pipeline runs fast for most partitions, but the last 1% of tasks take 45 minutes. What is happening and how do you fix it?",
        "This is data skew: one or a few join/groupBy keys (such as NULL or a high-volume customer ID) have far more rows than others, overloading a single executor while the rest sit idle. I would inspect task durations in the Spark UI to confirm skew, filter or handle NULL keys separately, enable Adaptive Query Execution (spark.sql.adaptive.skewJoin.enabled=true), or apply key salting / broadcast join if one side is small.",
        ["identify data skew via Spark UI straggler tasks", "filter/handle skewed NULL or hot keys", "use AQE skewJoin, broadcast join, or key salting"],
        diff="ADVANCED", cat="Real-Time Scenario", skill="PySpark",
    ),
    _qa(
        "How do you design an idempotent data pipeline so re-running a failed daily batch never creates duplicate records?",
        "To make a batch pipeline idempotent, we avoid blind APPENDs. Instead, we partition the target table by processing date (for example, event_date) and use partition overwrite (INSERT OVERWRITE / dynamic partition replace) or a MERGE/UPSERT keyed by a unique business ID. That way, if a job fails halfway or is backfilled for yesterday, re-running it produces the exact same target state with zero duplicates.",
        ["avoid blind appends on retries", "use partition overwrite by date or MERGE/UPSERT on unique key", "re-running produces identical state without duplicates"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="Data Pipelines",
    ),
    _qa(
        "Compare Parquet/Delta Lake with CSV for analytical data lakes. Why is columnar storage faster?",
        "CSV is row-based, uncompressed or text-heavy, and forces queries to read every column even if you only need two. Parquet is a columnar binary format with compression and min/max statistics per row group, allowing Spark or warehouses to skip irrelevant columns (column pruning) and skip entire blocks (predicate pushdown). Delta Lake adds ACID transactions, schema enforcement, and time travel on top of Parquet.",
        ["Parquet is columnar with compression and min/max stats", "enables column pruning and predicate pushdown", "Delta Lake adds ACID transactions and schema enforcement"],
        diff="BASIC", cat="Technical Knowledge", skill="Data Warehousing",
    ),
    _qa(
        "Explain Slowly Changing Dimensions (SCD Type 1 vs Type 2) in data warehousing with an example.",
        "SCD Type 1 overwrites the old attribute value with the new one, keeping no history—useful for fixing typos. SCD Type 2 preserves full historical changes by inserting a new row with effective_from, effective_to, and is_current flags. For example, if a customer moves from Chennai to Bengaluru, SCD Type 2 closes the old Chennai row and inserts a new active Bengaluru row so historical sales reports still reflect where they lived at the time of purchase.",
        ["SCD Type 1 overwrites old values with no history", "SCD Type 2 inserts a new versioned row with effective dates/is_current", "preserves historical accuracy for reporting"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Data Modeling",
    ),
    _qa(
        "An upstream API adds a new column and changes a field type from integer to string, breaking your nightly ingestion. How do you prevent this?",
        "I enforce data contracts and schema validation at the ingestion boundary. Before writing to curated warehouse tables, the pipeline checks incoming schemas against expected types: additive nullable columns can be evolved safely (schema evolution), while breaking type changes quarantine the bad batch to a dead-letter/staging area and alert the team instead of corrupting downstream dashboards.",
        ["validate schemas at ingestion boundary", "quarantine breaking changes and alert team", "support safe additive schema evolution"],
        diff="ADVANCED", cat="Problem-Solving", skill="Data Pipelines",
    ),
]


# --------------------------------------------------------------------------- Full Stack / React / Node.js
REACT_NODE_FULLSTACK_QA: list[RealisticQA] = [
    _qa(
        "In React, what is the difference between state and props, and why should state never be mutated directly?",
        "Props are read-only inputs passed from a parent component to a child, while state is mutable data managed internally by a component. State should never be mutated directly (for example, pushing into an array in place) because React relies on shallow reference comparison to detect changes; mutating in place keeps the same object reference so React skips re-rendering and can cause subtle UI bugs. Always create a new copy via setState or setter hooks.",
        ["props are read-only from parent; state is local component data", "direct mutation keeps same reference so React skips re-renders", "always return a new copy with setter/setState"],
        diff="BASIC", cat="Technical Knowledge", skill="React",
    ),
    _qa(
        "How does useEffect work in React, and what happens if you forget the dependency array or miss a cleanup function?",
        "useEffect runs side effects (like fetching data, subscribing to events, or timers) after React commits updates to the DOM. Without a dependency array, it runs after every single render, which can cause infinite loops if it updates state. With an empty array [], it runs once on mount. If you register a timer, WebSocket, or event listener without returning a cleanup function, old listeners accumulate on re-renders or unmount, causing memory leaks.",
        ["runs side effects after render", "missing dependency array runs every render and risks infinite loops", "cleanup function prevents memory leaks from timers/listeners"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="React",
    ),
    _qa(
        "A React data table with 1,000 rows feels laggy whenever the user types in a search box. How do you optimize it?",
        "First, I profile with React DevTools Profiler to see which components are re-rendering on every keystroke. Then I debounce the search input (e.g., 250ms) so filtering doesn't run on every character, wrap expensive filtered/sorted rows in useMemo, memoize row components with React.memo, and use list virtualization (like react-window) or server-side pagination so only visible rows are mounted in the DOM.",
        ["profile with React DevTools", "debounce search input and memoize with useMemo/React.memo", "use pagination or list virtualization for large tables"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="React",
    ),
    _qa(
        "Explain how the Node.js event loop handles concurrent requests on a single thread.",
        "Node.js runs JavaScript on a single main thread, while offloading non-blocking I/O operations (network requests, file reads, timers) to the OS kernel or libuv threadpool. When an I/O operation completes, its callback is queued and picked up by the event loop phases. Because the main thread does not sit idle waiting for I/O, Node.js handles thousands of concurrent connections efficiently—as long as CPU-heavy synchronous code doesn't block the loop.",
        ["single JS thread with libuv/OS handling async I/O", "callbacks queued and executed in event loop phases", "CPU-heavy sync work blocks all concurrent requests"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Node.js",
    ),
    _qa(
        "How does Express middleware work, and how would you implement JWT authentication middleware?",
        "Express middleware functions have access to (req, res, next) and execute sequentially in the request pipeline. An auth middleware reads the Authorization: Bearer <token> header, verifies the JWT signature and expiry, attaches the decoded user to req.user, and calls next(). If the token is missing or invalid, it immediately returns 401 Unauthorized without reaching the route handler.",
        ["middleware intercepts req/res and calls next()", "extract and verify Bearer JWT signature and expiry", "attach user to req or return 401 Unauthorized"],
        diff="BASIC", cat="Practical Coding", skill="Node.js",
    ),
    _qa(
        "Your frontend calls your backend API on a different domain or port and the browser blocks it with a CORS error. Why does that happen and how do you fix it properly?",
        "CORS (Cross-Origin Resource Sharing) is a browser security policy that blocks JavaScript from reading responses across different origins unless the server explicitly permits it. Note that Postman or curl bypasses CORS because it is enforced by browsers. To fix it properly, configure the backend to send Access-Control-Allow-Origin for your specific trusted frontend origins (never '*' when credentials/cookies are used) and handle OPTIONS preflight requests.",
        ["browser security policy blocking cross-origin responses", "configure backend Access-Control-Allow-Origin for trusted origins", "handle OPTIONS preflight requests and avoid wildcard with credentials"],
        diff="BASIC", cat="Real-Time Scenario", skill="Full Stack",
    ),
]


# --------------------------------------------------------------------------- Data Scientist / ML Engineer
ML_DS_QA: list[RealisticQA] = [
    _qa(
        "Explain the bias-variance trade-off and how you diagnose overfitting vs underfitting in a model.",
        "Bias is error from overly simplistic assumptions (underfitting), where both training and validation errors are high. Variance is sensitivity to noise in training data (overfitting), where training error is very low but validation error is much higher. I diagnose this using learning curves and cross-validation: to fix high bias, add better features or use a more expressive model; to fix high variance, gather more data, apply regularization, or prune/simplify the model.",
        ["bias is underfitting (high train and val error)", "variance is overfitting (low train error, high val error)", "diagnose with learning curves and fix via features/regularization/data"],
        diff="BASIC", cat="Technical Knowledge", skill="Machine Learning",
    ),
    _qa(
        "You are building a fraud detection model where only 0.5% of transactions are fraudulent. Why is accuracy misleading, and what metrics and techniques would you use?",
        "With 99.5% non-fraud data, a dummy model predicting 'not fraud' for everything achieves 99.5% accuracy while catching zero fraud. Instead, I use Precision, Recall, F1-score, and PR-AUC (Precision-Recall AUC), choosing thresholds based on the business cost of false positives vs false negatives. During training, I use stratified cross-validation, class_weight='balanced' or focal loss, or careful oversampling (SMOTE) inside CV folds only to avoid data leakage.",
        ["accuracy is misleading on imbalanced classes", "use Precision, Recall, F1, and PR-AUC", "use stratified splits, class weights, or in-fold resampling without leakage"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="Machine Learning",
    ),
    _qa(
        "What is data leakage in machine learning, and give an example of how it happens accidentally.",
        "Data leakage occurs when information from outside the training set—or future/target information that won't exist at prediction time—leaks into model training, giving artificially high offline scores that fail in production. A common example is fitting a StandardScaler or imputer on the entire dataset before splitting into train and test, or including a column like 'account_closed_date' when predicting customer churn.",
        ["training uses information unavailable at inference or from test set", "causes inflated offline metrics and production failure", "fit preprocessing inside Pipeline/train split only"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Data Science",
    ),
    _qa(
        "Your deployed ML model's prediction accuracy has slowly degraded over the past 3 months without any code changes. How do you investigate and handle it?",
        "This usually points to data drift (input feature distributions changed, e.g., new user demographics) or concept drift (the relationship between features and target changed, e.g., shifting buyer behavior). I would compare live feature distributions against the training baseline using PSI or KS tests, check upstream data pipelines for broken features/nulls, evaluate predictions against fresh ground-truth labels, and set up automated monitoring with scheduled retraining.",
        ["check for data drift vs concept drift", "validate upstream feature pipelines for nulls/schema changes", "compare live vs training distributions and retrain on fresh labels"],
        diff="ADVANCED", cat="Real-Time Scenario", skill="MLOps",
    ),
]


# --------------------------------------------------------------------------- Software Tester / QA
QA_TESTER_QA: list[RealisticQA] = [
    _qa(
        "Explain the Testing Pyramid and how you balance unit, integration, and end-to-end UI tests.",
        "The Testing Pyramid recommends having the largest base of fast, isolated unit tests, a middle layer of integration/API tests verifying contracts between modules and databases, and a smaller top layer of end-to-end UI tests for critical user journeys. Relying mostly on E2E UI tests makes suites slow and brittle; keeping the pyramid balanced gives fast feedback in CI while still catching real workflow bugs.",
        ["large base of fast unit tests, middle API/integration, small E2E UI layer", "balances feedback speed, reliability, and coverage"],
        diff="BASIC", cat="Technical Knowledge", skill="QA Testing",
    ),
    _qa(
        "What are Boundary Value Analysis and Equivalence Partitioning? Give a quick example.",
        "Equivalence Partitioning divides input data into valid and invalid groups where all values in a group should behave similarly, reducing redundant test cases. Boundary Value Analysis tests right at the edges of those ranges where off-by-one bugs usually hide. For example, if an age field accepts 18 to 60, we test 17, 18, 19 and 59, 60, 61 plus one middle value like 35.",
        ["Equivalence Partitioning groups inputs with similar expected behavior", "Boundary Value Analysis tests edge values like min-1, min, max, max+1"],
        diff="BASIC", cat="Technical Knowledge", skill="Test Design",
    ),
    _qa(
        "An automated UI test passes on your laptop but fails intermittently in CI. How do you debug and fix flaky tests?",
        "Flaky UI tests are almost always caused by race conditions (hardcoded sleep instead of waiting for network/element state), shared test data collisions, or viewport differences in headless browsers. I inspect CI screenshots, DOM logs, and network traces first, replace arbitrary sleeps with explicit waits for API responses or visible elements, and ensure each test creates isolated test data.",
        ["replace fixed sleeps with explicit waits for element/API readiness", "inspect CI screenshots and traces", "isolate test data so parallel tests don't collide"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="Automation",
    ),
    _qa(
        "How do you test a REST API manually or automatically? What assertions do you check beyond HTTP 200?",
        "Beyond checking the HTTP status code (200, 201, 400, 401, 404), I verify the JSON response schema and field types, business values (calculations, IDs), response headers, and side effects in the database. I also test negative cases—missing required fields, invalid types, unauthorized tokens, and duplicate submissions—plus response time limits.",
        ["check status codes, response schema, business values, and DB state", "test negative cases, validation errors, and auth boundaries"],
        diff="BASIC", cat="Technical Knowledge", skill="API Testing",
    ),
]


# --------------------------------------------------------------------------- DevOps Engineer
DEVOPS_QA: list[RealisticQA] = [
    _qa(
        "Explain the difference between a Docker image and a Docker container, and how multi-stage Dockerfiles help.",
        "A Docker image is a read-only template containing the application code, runtime, and dependencies packaged in layers. A container is a live, runnable instance created from that image with a writable layer. Multi-stage Dockerfiles use a heavy builder stage (with compilers and dev tools) to build the artifact, then copy only the compiled output into a minimal runtime image like alpine or slim—making images much smaller and reducing security vulnerabilities.",
        ["image is read-only template; container is running instance", "multi-stage builds copy only runtime artifacts to a slim base image", "reduces image size and attack surface"],
        diff="BASIC", cat="Technical Knowledge", skill="Docker",
    ),
    _qa(
        "In Kubernetes, what happens when a Pod is in CrashLoopBackOff, and how do you troubleshoot it?",
        "CrashLoopBackOff means Kubernetes starts the container, it crashes repeatedly, and Kubernetes waits with exponential backoff before restarting it. To debug it, I run kubectl describe pod <name> to check events (such as OOMKilled or failed probes) and kubectl logs <name> --previous to read the stdout/stderr from the last crash. Common causes are missing environment variables, bad startup commands, failing database connections, or insufficient memory limits.",
        ["container repeatedly crashes and restarts with backoff", "use kubectl describe pod and kubectl logs --previous", "check env vars, OOMKilled, probe failures, or app errors"],
        diff="INTERMEDIATE", cat="Real-Time Scenario", skill="Kubernetes",
    ),
    _qa(
        "Compare Blue-Green deployment vs Canary deployment. Which would you choose for a high-risk database/API release?",
        "In Blue-Green deployment, two identical environments exist: Blue serves live traffic while Green is updated and tested; once verified, traffic switches all at once, allowing instant rollback by switching back. In Canary deployment, a small percentage of traffic (like 5%) routes to the new version first while monitoring error rates and latency before scaling to 100%. Canary is safer for high-risk API releases because blast radius is small while real traffic validates behavior.",
        ["Blue-Green switches 100% traffic between two identical environments for fast rollback", "Canary routes small % of traffic first to limit blast radius", "monitor error rates/latency before full rollout"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="CI/CD",
    ),
    _qa(
        "How do you manage secrets (API keys, DB passwords) securely in a CI/CD pipeline and Kubernetes/cloud setup?",
        "Secrets should never be committed to Git or baked into Docker images. In CI/CD, I store them in encrypted CI secret stores (like GitHub Actions Secrets or Vault) and inject them at runtime. In production, I use a managed secrets manager (AWS Secrets Manager, HashiCorp Vault, or External Secrets Operator) with least-privilege IAM roles, short-lived tokens where possible, and masked logs so secrets never appear in build output.",
        ["never commit secrets to Git or bake into images", "use encrypted CI secrets and cloud Secrets Manager / Vault", "apply least-privilege IAM and mask secrets in logs"],
        diff="INTERMEDIATE", cat="Technical Knowledge", skill="Cloud & Security",
    ),
]


# --------------------------------------------------------------------------- Role Matcher & Lookup
def _role_packs_for(role_title: str, skills: list[str] | None = None) -> list[list[RealisticQA]]:
    """Select the ordered list of realistic Q&A packs matching the job role and skills."""
    t = (role_title or "").lower()
    sk_blob = " ".join(str(s).lower() for s in (skills or []))
    packs: list[list[RealisticQA]] = []

    if "senior" in t and "python" in t:
        packs.extend([PYTHON_QA, DATA_ENGINEER_QA[:3]])
    elif "python" in t:
        packs.extend([PYTHON_QA])
    elif "java" in t:
        packs.extend([JAVA_QA])
    elif "react" in t or "frontend" in t:
        packs.extend([REACT_NODE_FULLSTACK_QA])
    elif "node" in t:
        packs.extend([REACT_NODE_FULLSTACK_QA])
    elif "full stack" in t or "fullstack" in t or "software engineer" in t or "software developer" in t:
        packs.extend([REACT_NODE_FULLSTACK_QA, PYTHON_QA[:8], JAVA_QA[:4]])
    elif "data analyst" in t or "power bi" in t or "bi " in t or "sql developer" in t or "business analyst" in t:
        packs.extend([DATA_ANALYST_QA])
    elif "data engineer" in t or "etl" in t:
        packs.extend([DATA_ENGINEER_QA, DATA_ANALYST_QA[:4], PYTHON_QA[:4]])
    elif "data scientist" in t or "machine learning" in t or "ml " in t or "ai " in t:
        packs.extend([ML_DS_QA, PYTHON_QA[:6], DATA_ANALYST_QA[:3]])
    elif "test" in t or "qa" in t or "quality" in t:
        packs.extend([QA_TESTER_QA, PYTHON_QA[:3]])
    elif "devops" in t or "sre" in t or "cloud" in t or "infrastructure" in t:
        packs.extend([DEVOPS_QA, PYTHON_QA[:3]])
    else:
        # Match by skills if role title is custom
        if "python" in sk_blob:
            packs.append(PYTHON_QA)
        if "java" in sk_blob:
            packs.append(JAVA_QA)
        if "react" in sk_blob or "node" in sk_blob or "javascript" in sk_blob:
            packs.append(REACT_NODE_FULLSTACK_QA)
        if "sql" in sk_blob or "power bi" in sk_blob or "excel" in sk_blob:
            packs.append(DATA_ANALYST_QA)
        if "spark" in sk_blob or "etl" in sk_blob:
            packs.append(DATA_ENGINEER_QA)
        if "docker" in sk_blob or "kubernetes" in sk_blob or "ci/cd" in sk_blob:
            packs.append(DEVOPS_QA)
        if not packs:
            packs.extend([PYTHON_QA[:6], DATA_ANALYST_QA[:4]])
    return packs


def get_realistic_questions_for_role(
    role_title: str,
    *,
    skills: list[str] | None = None,
    exp_level: str = "Mid-Level",
) -> list[RealisticQA]:
    """Return deduplicated, role-relevant realistic interview Q&A items."""
    packs = _role_packs_for(role_title, skills)
    seen: set[str] = set()
    out: list[RealisticQA] = []
    for pack in packs:
        for item in pack:
            key = item.question.lower().strip()
            if key in seen:
                continue
            seen.add(key)
            out.append(item)

    # Sort cleanly so Beginner -> Intermediate -> Advanced are well balanced
    order = {"BASIC": 0, "INTERMEDIATE": 1, "ADVANCED": 2}
    if "senior" in (role_title or "").lower() or "lead" in (exp_level or "").lower():
        order = {"INTERMEDIATE": 0, "ADVANCED": 1, "BASIC": 2}
    out.sort(key=lambda x: order.get(x.difficulty, 1))
    return out


# --------------------------------------------------------------------------- Coding / Practical Technical Questions
@dataclass(frozen=True)
class RealisticCodingQA:
    title: str
    question: str
    expected_input: str
    expected_output: str
    constraints: str
    default_language: str
    supported_languages: tuple[str, ...]
    starter_code: str
    reference_code: str
    explanation: str
    test_cases: tuple[dict, ...]
    edge_cases: tuple[str, ...]
    evaluation_criteria: tuple[str, ...]
    difficulty: str
    category: str
    skill: str


def _cqa(
    title: str,
    q: str,
    *,
    inp: str,
    out: str,
    constraints: str,
    lang: str,
    langs: tuple[str, ...],
    starter: str,
    ref_code: str,
    explanation: str,
    tests: list[dict],
    edges: list[str],
    criteria: list[str],
    diff: str = "INTERMEDIATE",
    cat: str = "Practical Coding",
    skill: str = "Python",
) -> RealisticCodingQA:
    return RealisticCodingQA(
        title=title, question=q.strip(), expected_input=inp, expected_output=out,
        constraints=constraints, default_language=lang, supported_languages=langs,
        starter_code=starter, reference_code=ref_code.strip(), explanation=explanation.strip(),
        test_cases=tuple(tests), edge_cases=tuple(edges), evaluation_criteria=tuple(criteria),
        difficulty=diff, category=cat, skill=skill,
    )


PYTHON_CODING_QA: list[RealisticCodingQA] = [
    _cqa(
        "Find Duplicate Elements",
        "Write a Python function `solve(numbers)` to find all duplicate elements in a given list (preserving order of first duplicate appearance).",
        inp="[1, 2, 3, 2, 4, 5, 1]", out="[2, 1] (or [1, 2])",
        constraints="0 <= len(numbers) <= 10^5; O(n) time preferred.",
        lang="python", langs=("python",),
        starter="def solve(numbers):\n    # Write your solution here\n    return []\n",
        ref_code=(
            "def solve(numbers):\n"
            "    seen = set()\n"
            "    duplicates = []\n"
            "    added = set()\n"
            "    for num in numbers:\n"
            "        if num in seen and num not in added:\n"
            "            duplicates.append(num)\n"
            "            added.add(num)\n"
            "        seen.add(num)\n"
            "    return duplicates"
        ),
        explanation="The function tracks seen elements in a set for O(1) lookup and collects each repeated value once in a duplicates list.",
        tests=[
            {"input": [[1, 2, 3, 2, 4, 5, 1]], "expected": [2, 1]},
            {"input": [[1, 2, 3]], "expected": []},
            {"input": [[]], "expected": []},
        ],
        edges=["Empty list returns []", "Elements appearing 3+ times appear once in output", "Negative or zero values handled"],
        criteria=["Uses O(n) set lookup rather than nested O(n^2) loops", "Handles empty list and multiple duplicates cleanly"],
        diff="BASIC", cat="Data Structures", skill="Python",
    ),
    _cqa(
        "Palindrome Check",
        "Write a Python function `solve(text)` that checks whether a string is a palindrome (case-insensitive, ignoring spaces and punctuation).",
        inp='"A man, a plan, a canal: Panama"', out="True",
        constraints="0 <= len(text) <= 10^5; return bool.",
        lang="python", langs=("python",),
        starter="def solve(text: str) -> bool:\n    # Write your solution here\n    return False\n",
        ref_code=(
            "def solve(text: str) -> bool:\n"
            "    cleaned = [ch.lower() for ch in text if ch.isalnum()]\n"
            "    return cleaned == cleaned[::-1]"
        ),
        explanation="Filters alphanumeric characters, normalizes case to lowercase, and checks if the sequence equals its reverse.",
        tests=[
            {"input": ["A man, a plan, a canal: Panama"], "expected": True},
            {"input": ["race a car"], "expected": False},
            {"input": [""], "expected": True},
        ],
        edges=["Empty or whitespace-only string", "Mixed uppercase/lowercase and punctuation"],
        criteria=["Normalizes case and non-alphanumeric characters", "Linear O(n) time"],
        diff="BASIC", cat="String Manipulation", skill="Python",
    ),
    _cqa(
        "Second Largest Number",
        "Implement a Python function `solve(nums)` to find the second-largest distinct number in a list, or None if fewer than two distinct numbers exist.",
        inp="[10, 20, 4, 45, 99, 99]", out="45",
        constraints="0 <= len(nums) <= 10^5; O(n) single-pass preferred.",
        lang="python", langs=("python",),
        starter="def solve(nums):\n    # Write your solution here\n    return None\n",
        ref_code=(
            "def solve(nums):\n"
            "    first = second = None\n"
            "    for n in nums:\n"
            "        if n == first or n == second:\n"
            "            continue\n"
            "        if first is None or n > first:\n"
            "            second, first = first, n\n"
            "        elif second is None or n > second:\n"
            "            second = n\n"
            "    return second"
        ),
        explanation="Maintains top two distinct values in a single O(n) pass without sorting, handling duplicate maximums properly.",
        tests=[
            {"input": [[10, 20, 4, 45, 99, 99]], "expected": 45},
            {"input": [[5, 5, 5]], "expected": None},
            {"input": [[-10, -3, -20]], "expected": -10},
        ],
        edges=["All elements identical returns None", "Negative numbers", "List of length < 2"],
        criteria=["Handles duplicate max values", "Handles negative numbers and returns None safely"],
        diff="INTERMEDIATE", cat="Arrays & Logic", skill="Python",
    ),
    _cqa(
        "Word Frequency Counter",
        "Write a Python function `solve(sentence)` that returns a dictionary mapping each lowercase word in a sentence to its frequency count.",
        inp='"Python is great and Python is fast"', out="{'python': 2, 'is': 2, 'great': 1, 'and': 1, 'fast': 1}",
        constraints="Ignore extra whitespace; empty string returns {}.",
        lang="python", langs=("python",),
        starter="def solve(sentence: str) -> dict:\n    # Write your solution here\n    return {}\n",
        ref_code=(
            "import re\n"
            "def solve(sentence: str) -> dict:\n"
            "    counts = {}\n"
            "    for word in re.findall(r'[a-z0-9]+', (sentence or '').lower()):\n"
            "        counts[word] = counts.get(word, 0) + 1\n"
            "    return counts"
        ),
        explanation="Tokenizes lowercase alphanumeric words using regex and accumulates counts in a dictionary in O(n) time.",
        tests=[
            {"input": ["Python is great and Python is fast"], "expected": {"python": 2, "is": 2, "great": 1, "and": 1, "fast": 1}},
            {"input": [""], "expected": {}},
        ],
        edges=["Empty string", "Mixed case and punctuation"],
        criteria=["Case-insensitive counting", "Clean dictionary aggregation"],
        diff="BASIC", cat="Dictionaries & Text", skill="Python",
    ),
    _cqa(
        "Two Sum Indices",
        "Write a Python function `solve(nums, target)` that returns `[i, j]` (`i < j`) for the two numbers adding up to `target`.",
        inp="nums = [2, 7, 11, 15], target = 9", out="[0, 1]",
        constraints="O(n) time using hash map.",
        lang="python", langs=("python",),
        starter="def solve(nums, target):\n    return []\n",
        ref_code="def solve(nums, target):\n    seen = {}\n    for i, x in enumerate(nums):\n        if target - x in seen:\n            return [seen[target - x], i]\n        seen[x] = i\n    return []",
        explanation="Stores seen values and their indices in a dictionary to find complements in O(1).",
        tests=[{"input": [[2, 7, 11, 15], 9], "expected": [0, 1]}],
        edges=["Negative numbers", "Same value used twice"], criteria=["O(n) hash map"], diff="BASIC", cat="Hash Maps", skill="Python",
    ),
    _cqa(
        "Valid Parentheses",
        "Write a Python function `solve(s)` returning True if brackets `()[]{}` in `s` are balanced and properly nested.",
        inp='"({[]})"', out="True",
        constraints="O(n) stack-based solution.",
        lang="python", langs=("python",),
        starter="def solve(s: str) -> bool:\n    return False\n",
        ref_code="def solve(s: str) -> bool:\n    st, mp = [], {')': '(', ']': '[', '}': '{'}\n    for ch in s:\n        if ch in mp:\n            if not st or st.pop() != mp[ch]: return False\n        elif ch in '([{':\n            st.append(ch)\n    return not st",
        explanation="Uses a stack to match opening brackets with closing brackets in LIFO order.",
        tests=[{"input": ["({[]})"], "expected": True}, {"input": ["(]"], "expected": False}],
        edges=["Empty string", "Unclosed opening bracket"], criteria=["Stack LIFO matching"], diff="INTERMEDIATE", cat="Stacks", skill="Python",
    ),
    _cqa(
        "Flatten Nested List",
        "Write a recursive Python function `solve(nested)` that flattens arbitrarily nested lists of integers into a single list.",
        inp="[1, [2, [3, 4], 5], 6]", out="[1, 2, 3, 4, 5, 6]",
        constraints="Handle any nesting depth.",
        lang="python", langs=("python",),
        starter="def solve(nested):\n    return []\n",
        ref_code="def solve(nested):\n    out = []\n    for item in nested:\n        if isinstance(item, list): out.extend(solve(item))\n        else: out.append(item)\n    return out",
        explanation="Recursively extends the output list whenever an element is a list.",
        tests=[{"input": [[1, [2, [3, 4], 5], 6]], "expected": [1, 2, 3, 4, 5, 6]}],
        edges=["Empty sublists", "Already flat list"], criteria=["Clean recursion"], diff="INTERMEDIATE", cat="Recursion", skill="Python",
    ),
    _cqa(
        "Group Anagrams",
        "Write a Python function `solve(words)` that groups anagrams together as a list of lists.",
        inp='["eat", "tea", "tan", "ate", "nat", "bat"]', out='[["eat", "tea", "ate"], ["tan", "nat"], ["bat"]]',
        constraints="O(n * k log k) using sorted key.",
        lang="python", langs=("python",),
        starter="def solve(words):\n    return []\n",
        ref_code="def solve(words):\n    groups = {}\n    for w in words:\n        k = ''.join(sorted(w))\n        groups.setdefault(k, []).append(w)\n    return list(groups.values())",
        explanation="Uses sorted characters as canonical dictionary key to bucket anagrams together.",
        tests=[{"input": [["eat", "tea", "tan", "ate", "nat", "bat"]], "expected": [["eat", "tea", "ate"], ["tan", "nat"], ["bat"]]}],
        edges=["Empty list", "Single-character strings"], criteria=["Canonical key grouping"], diff="INTERMEDIATE", cat="Hashing", skill="Python",
    ),
    _cqa(
        "Merge Sorted Intervals",
        "Write a Python function `solve(intervals)` that merges all overlapping `[start, end]` intervals.",
        inp="[[1, 3], [2, 6], [8, 10], [15, 18]]", out="[[1, 6], [8, 10], [15, 18]]",
        constraints="Sort by start time and merge in O(n log n).",
        lang="python", langs=("python",),
        starter="def solve(intervals):\n    return []\n",
        ref_code="def solve(intervals):\n    if not intervals: return []\n    intervals = sorted(intervals)\n    out = [intervals[0][:]]\n    for s, e in intervals[1:]:\n        if s <= out[-1][1]: out[-1][1] = max(out[-1][1], e)\n        else: out.append([s, e])\n    return out",
        explanation="Sorts intervals by start value and extends the last merged interval whenever overlap occurs.",
        tests=[{"input": [[[1, 3], [2, 6], [8, 10], [15, 18]]], "expected": [[1, 6], [8, 10], [15, 18]]}],
        edges=["Empty list", "Touching boundaries like [1,4],[4,5]"], criteria=["Sort then single pass merge"], diff="INTERMEDIATE", cat="Intervals", skill="Python",
    ),
    _cqa(
        "First Missing Positive Integer",
        "Write a Python function `solve(nums)` to find the smallest missing positive integer (> 0).",
        inp="[3, 4, -1, 1]", out="2",
        constraints="Handle negatives, zeros, and duplicates.",
        lang="python", langs=("python",),
        starter="def solve(nums):\n    return 1\n",
        ref_code="def solve(nums):\n    s = set(nums)\n    i = 1\n    while i in s: i += 1\n    return i",
        explanation="Checks positive integers starting from 1 against a hash set for O(1) membership.",
        tests=[{"input": [[3, 4, -1, 1]], "expected": 2}, {"input": [[1, 2, 0]], "expected": 3}],
        edges=["All negative integers", "Empty list"], criteria=["Correctly starts at 1"], diff="INTERMEDIATE", cat="Arrays", skill="Python",
    ),
    _cqa(
        "LRU Cache Design",
        "Implement a simple `LRUCache` class in Python with `get(key)` and `put(key, value)` in O(1) average time.",
        inp="cap=2; put(1,1), put(2,2), get(1), put(3,3), get(2)", out="get(1)->1, get(2)->-1",
        constraints="Evict least recently used item when capacity exceeded.",
        lang="python", langs=("python",),
        starter="from collections import OrderedDict\nclass LRUCache:\n    def __init__(self, capacity: int): pass\n",
        ref_code="from collections import OrderedDict\nclass LRUCache:\n    def __init__(self, cap: int):\n        self.cap, self.od = cap, OrderedDict()\n    def get(self, k):\n        if k not in self.od: return -1\n        self.od.move_to_end(k)\n        return self.od[k]\n    def put(self, k, v):\n        self.od[k] = v\n        self.od.move_to_end(k)\n        if len(self.od) > self.cap: self.od.popitem(last=False)",
        explanation="OrderedDict tracks insertion/access order with O(1) move_to_end and popitem(last=False).",
        tests=[], edges=["Updating existing key refreshes recency"], criteria=["O(1) get and put with eviction"], diff="ADVANCED", cat="OOP & System Design", skill="Python",
    ),
    _cqa(
        "Binary Search",
        "Write a Python function `solve(nums, target)` that performs binary search on a sorted list and returns the index or -1.",
        inp="nums = [-1, 0, 3, 5, 9, 12], target = 9", out="4",
        constraints="O(log n) time complexity.",
        lang="python", langs=("python",),
        starter="def solve(nums, target):\n    return -1\n",
        ref_code="def solve(nums, target):\n    lo, hi = 0, len(nums) - 1\n    while lo <= hi:\n        mid = (lo + hi) // 2\n        if nums[mid] == target: return mid\n        if nums[mid] < target: lo = mid + 1\n        else: hi = mid - 1\n    return -1",
        explanation="Halves the search window each iteration until target is found or bounds cross.",
        tests=[{"input": [[-1, 0, 3, 5, 9, 12], 9], "expected": 4}, {"input": [[1, 2, 3], 5], "expected": -1}],
        edges=["Empty list", "Target not present"], criteria=["O(log n) bounds update"], diff="BASIC", cat="Searching", skill="Python",
    ),
    _cqa(
        "Longest Substring Without Repeating Characters",
        "Write a Python function `solve(s)` that returns the length of the longest substring without repeating characters.",
        inp='"abcabcbb"', out="3",
        constraints="O(n) sliding window.",
        lang="python", langs=("python",),
        starter="def solve(s: str) -> int:\n    return 0\n",
        ref_code="def solve(s: str) -> int:\n    last, start, best = {}, 0, 0\n    for i, ch in enumerate(s):\n        if ch in last and last[ch] >= start: start = last[ch] + 1\n        last[ch] = i\n        best = max(best, i - start + 1)\n    return best",
        explanation="Slides window start past previous duplicate character index in O(n) single pass.",
        tests=[{"input": ["abcabcbb"], "expected": 3}, {"input": ["bbbbb"], "expected": 1}],
        edges=["Empty string", "All unique characters"], criteria=["O(n) sliding window"], diff="INTERMEDIATE", cat="Sliding Window", skill="Python",
    ),
    _cqa(
        "Top K Frequent Elements",
        "Write a Python function `solve(nums, k)` returning the `k` most frequent elements.",
        inp="nums = [1, 1, 1, 2, 2, 3], k = 2", out="[1, 2]",
        constraints="Return list of length k.",
        lang="python", langs=("python",),
        starter="def solve(nums, k):\n    return []\n",
        ref_code="from collections import Counter\ndef solve(nums, k):\n    return [item for item, _ in Counter(nums).most_common(k)]",
        explanation="Counts occurrences with Counter and extracts the top k items.",
        tests=[{"input": [[1, 1, 1, 2, 2, 3], 2], "expected": [1, 2]}],
        edges=["k equals number of unique elements"], criteria=["Accurate frequency ranking"], diff="INTERMEDIATE", cat="Collections", skill="Python",
    ),
    _cqa(
        "Rate Limiter Token Bucket Check",
        "Write a Python function `solve(timestamps, limit, window)` that returns a list of booleans indicating whether each sorted request timestamp is allowed under `limit` requests per `window` seconds.",
        inp="timestamps = [1, 2, 3, 4, 12], limit = 3, window = 10", out="[True, True, True, False, True]",
        constraints="Sliding window over sorted timestamps.",
        lang="python", langs=("python",),
        starter="def solve(timestamps, limit, window):\n    return []\n",
        ref_code="from collections import deque\ndef solve(timestamps, limit, window):\n    q, out = deque(), []\n    for t in timestamps:\n        while q and t - q[0] >= window: q.popleft()\n        if len(q) < limit: q.append(t); out.append(True)\n        else: out.append(False)\n    return out",
        explanation="Maintains a deque of accepted timestamps within the active window and rejects requests once limit is reached.",
        tests=[{"input": [[1, 2, 3, 4, 12], 3, 10], "expected": [True, True, True, False, True]}],
        edges=["Boundary t - q[0] == window"], criteria=["Sliding window deque"], diff="ADVANCED", cat="Backend Logic", skill="Python",
    ),
    _cqa(
        "Reverse Words in a Sentence",
        "Write a Python function `solve(sentence)` that reverses the order of words while collapsing extra spaces.",
        inp='"  hello   world python  "', out='"python world hello"',
        constraints="Trim leading/trailing spaces.",
        lang="python", langs=("python",),
        starter="def solve(sentence: str) -> str:\n    return ''\n",
        ref_code="def solve(sentence: str) -> str:\n    return ' '.join((sentence or '').split()[::-1])",
        explanation="Splits on arbitrary whitespace, reverses the word list, and joins with single spaces.",
        tests=[{"input": ["  hello   world python  "], "expected": "python world hello"}],
        edges=["Multiple spaces", "Empty string"], criteria=["Clean whitespace normalization"], diff="BASIC", cat="String Manipulation", skill="Python",
    ),
]

JAVA_CODING_QA: list[RealisticCodingQA] = [
    _cqa(
        "Find Duplicate Elements in Java",
        "Write a Java method `findDuplicates(List<Integer> nums)` using a HashSet to return duplicate elements without repeating the same duplicate.",
        inp="[1, 2, 3, 2, 4, 5, 1]", out="[2, 1]",
        constraints="O(n) time complexity using Java Collections.",
        lang="java", langs=("java",),
        starter="import java.util.*;\n\npublic class Solution {\n    public static List<Integer> findDuplicates(List<Integer> nums) {\n        // Write your code here\n        return new ArrayList<>();\n    }\n}\n",
        ref_code=(
            "public static List<Integer> findDuplicates(List<Integer> nums) {\n"
            "    Set<Integer> seen = new HashSet<>();\n"
            "    Set<Integer> added = new HashSet<>();\n"
            "    List<Integer> out = new ArrayList<>();\n"
            "    for (Integer n : nums) {\n"
            "        if (!seen.add(n) && added.add(n)) out.add(n);\n"
            "    }\n"
            "    return out;\n"
            "}"
        ),
        explanation="HashSet.add returns false if the element already exists, letting us detect duplicates in O(1) average time.",
        tests=[], edges=["Empty or null list", "Negative integers", "Elements repeated 3+ times"],
        criteria=["Uses HashSet O(1) lookup", "Avoids duplicate entries in result"],
        diff="BASIC", cat="Java Collections", skill="Java",
    ),
    _cqa(
        "Group Employees by Department (Streams)",
        "Using Java Streams, write a method that takes `List<Employee>` and returns `Map<String, Long>` counting employees per department.",
        inp='[Employee("A", "Eng"), Employee("B", "HR"), Employee("C", "Eng")]', out='{"Eng": 2, "HR": 1}',
        constraints="Use Collectors.groupingBy and Collectors.counting.",
        lang="java", langs=("java",),
        starter="Map<String, Long> countByDept(List<Employee> employees) {\n    // Write Stream pipeline here\n    return Map.of();\n}\n",
        ref_code=(
            "Map<String, Long> countByDept(List<Employee> employees) {\n"
            "    if (employees == null) return Map.of();\n"
            "    return employees.stream()\n"
            "        .filter(e -> e.getDepartment() != null)\n"
            "        .collect(Collectors.groupingBy(Employee::getDepartment, Collectors.counting()));\n"
            "}"
        ),
        explanation="Filters null departments and uses Collectors.groupingBy with Collectors.counting for a concise O(n) aggregation.",
        tests=[], edges=["Null list or null department", "Empty list"],
        criteria=["Proper Collectors.groupingBy usage", "Null-safe stream pipeline"],
        diff="INTERMEDIATE", cat="Java Streams", skill="Java",
    ),
]

REACT_NODE_CODING_QA: list[RealisticCodingQA] = [
    _cqa(
        "Debounced Search Filter in React",
        "Write a React functional component `SearchUsers({ users })` with a text input that debounces filtering by 300ms and renders matching user names.",
        inp='users = [{id: 1, name: "Alice"}, {id: 2, name: "Bob"}]', out="Filtered list updated 300ms after typing stops",
        constraints="Use React hooks (useState, useEffect) and clean up timer on unmount.",
        lang="javascript", langs=("javascript", "python"),
        starter="import React, { useState, useEffect } from 'react';\n\nexport function SearchUsers({ users = [] }) {\n  // Write your component here\n}\n",
        ref_code=(
            "export function SearchUsers({ users = [] }) {\n"
            "  const [query, setQuery] = useState('');\n"
            "  const [debounced, setDebounced] = useState('');\n"
            "  useEffect(() => {\n"
            "    const t = setTimeout(() => setDebounced(query.trim().toLowerCase()), 300);\n"
            "    return () => clearTimeout(t);\n"
            "  }, [query]);\n"
            "  const filtered = users.filter(u => u.name.toLowerCase().includes(debounced));\n"
            "  return (<div><input value={query} onChange={e => setQuery(e.target.value)} />\n"
            "    <ul>{filtered.map(u => <li key={u.id}>{u.name}</li>)}</ul></div>);\n"
            "}"
        ),
        explanation="Uses a useEffect timer with cleanup clearTimeout to debounce input changes before filtering the rendered list.",
        tests=[], edges=["Empty users array", "Case-insensitive search", "Timer cleanup on unmount"],
        criteria=["Proper useEffect cleanup", "Case-insensitive filtering and stable key prop"],
        diff="INTERMEDIATE", cat="React Hooks", skill="React",
    ),
    _cqa(
        "Express JWT Auth Middleware",
        "Write an Express middleware `requireAuth(req, res, next)` that validates a Bearer JWT token from the Authorization header.",
        inp="Authorization: Bearer <token>", out="Calls next() with req.user set, or returns 401 JSON",
        constraints="Handle missing header, invalid prefix, and expired/invalid tokens.",
        lang="javascript", langs=("javascript",),
        starter="function requireAuth(req, res, next) {\n  // Verify Bearer token\n}\n",
        ref_code=(
            "function requireAuth(req, res, next) {\n"
            "  const hdr = req.headers.authorization || '';\n"
            "  if (!hdr.startsWith('Bearer ')) return res.status(401).json({ error: 'Missing token' });\n"
            "  try {\n"
            "    req.user = jwt.verify(hdr.slice(7), process.env.JWT_SECRET);\n"
            "    return next();\n"
            "  } catch (err) {\n"
            "    return res.status(401).json({ error: 'Invalid or expired token' });\n"
            "  }\n"
            "}"
        ),
        explanation="Extracts the Bearer token safely, verifies signature/expiry via jwt.verify inside try/catch, and attaches req.user.",
        tests=[], edges=["Missing Authorization header", "Malformed scheme", "Expired token"],
        criteria=["Returns 401 without calling next() on failure", "Handles jwt.verify exceptions safely"],
        diff="BASIC", cat="Node.js / Express", skill="Node.js",
    ),
]

DATA_ANALYST_CODING_QA: list[RealisticCodingQA] = [
    _cqa(
        "SQL – Top 3 Highest-Paid Employees per Department",
        "Write a SQL query to find the top 3 highest-paid employees in each department from `employees(id, name, department, salary)`.",
        inp="employees(id, name, department, salary)", out="name, department, salary for top 3 per department",
        constraints="Handle salary ties fairly using DENSE_RANK().",
        lang="sql_postgresql", langs=("sql_postgresql", "sql_mysql", "sql_sqlserver"),
        starter="-- Write your SQL query here\nSELECT name, department, salary\nFROM employees;\n",
        ref_code=(
            "WITH ranked AS (\n"
            "  SELECT name, department, salary,\n"
            "         DENSE_RANK() OVER (PARTITION BY department ORDER BY salary DESC) AS rnk\n"
            "  FROM employees\n"
            ")\n"
            "SELECT name, department, salary\n"
            "FROM ranked\n"
            "WHERE rnk <= 3;"
        ),
        explanation="Uses a CTE with DENSE_RANK() partitioned by department ordered by descending salary, then filters rank <= 3.",
        tests=[], edges=["Tied salaries", "Department with fewer than 3 employees"],
        criteria=["Uses window function with PARTITION BY department", "Filters ranked CTE rather than invalid WHERE on window"],
        diff="INTERMEDIATE", cat="SQL Window Functions", skill="SQL",
    ),
    _cqa(
        "SQL – Monthly Revenue & Order Count",
        "Write a SQL query to calculate monthly total revenue and unique customer count for completed orders in 2026.",
        inp="orders(order_id, customer_id, order_date, amount, status)", out="month, total_revenue, unique_customers",
        constraints="Filter status = 'COMPLETED' and order_date in 2026.",
        lang="sql_postgresql", langs=("sql_postgresql", "sql_mysql", "sql_sqlserver"),
        starter="-- Write your SQL aggregation query here\n",
        ref_code=(
            "SELECT DATE_TRUNC('month', order_date) AS month,\n"
            "       SUM(amount) AS total_revenue,\n"
            "       COUNT(DISTINCT customer_id) AS unique_customers\n"
            "FROM orders\n"
            "WHERE status = 'COMPLETED'\n"
            "  AND order_date >= '2026-01-01' AND order_date < '2027-01-01'\n"
            "GROUP BY DATE_TRUNC('month', order_date)\n"
            "ORDER BY month;"
        ),
        explanation="Filters completed 2026 orders, truncates dates to month, and computes SUM(amount) plus COUNT(DISTINCT customer_id).",
        tests=[], edges=["Duplicate orders per customer in same month", "Non-completed statuses excluded"],
        criteria=["Uses COUNT(DISTINCT customer_id)", "Filters before GROUP BY"],
        diff="BASIC", cat="SQL Aggregation", skill="SQL",
    ),
    _cqa(
        "Pandas – Clean Duplicate & Null Sales Rows",
        "Write a Python function `solve(records)` that takes a list of sale dicts `{'order_id', 'amount'}` and returns total revenue after deduplicating by `order_id` and ignoring None/negative amounts.",
        inp='[{"order_id": 1, "amount": 100}, {"order_id": 1, "amount": 100}, {"order_id": 2, "amount": None}, {"order_id": 3, "amount": 50}]',
        out="150",
        constraints="Return numeric sum; handle empty list.",
        lang="python", langs=("python",),
        starter="def solve(records):\n    # Deduplicate by order_id and sum valid positive amounts\n    return 0\n",
        ref_code=(
            "def solve(records):\n"
            "    seen = set()\n"
            "    total = 0\n"
            "    for r in records or []:\n"
            "        oid, amt = r.get('order_id'), r.get('amount')\n"
            "        if oid is None or oid in seen or amt is None or amt < 0:\n"
            "            continue\n"
            "        seen.add(oid)\n"
            "        total += amt\n"
            "    return total"
        ),
        explanation="Tracks seen order_ids to prevent double counting, skips null/negative amounts, and sums valid revenue.",
        tests=[
            {"input": [[{"order_id": 1, "amount": 100}, {"order_id": 1, "amount": 100}, {"order_id": 2, "amount": None}, {"order_id": 3, "amount": 50}]], "expected": 150},
            {"input": [[]], "expected": 0},
        ],
        edges=["Duplicate order_id", "None or negative amounts", "Empty input"],
        criteria=["Deduplicates by order_id", "Safely skips None and invalid amounts"],
        diff="INTERMEDIATE", cat="Data Cleaning (Python)", skill="Python",
    ),
    _cqa(
        "SQL – Find Duplicate Customer Emails",
        "Write a SQL query to find all duplicate email addresses in `customers(id, email)`.",
        inp="customers(id, email)", out="email, cnt for cnt > 1",
        constraints="Use GROUP BY and HAVING.",
        lang="sql_postgresql", langs=("sql_postgresql", "sql_mysql", "sql_sqlserver"),
        starter="SELECT email, COUNT(*) AS cnt FROM customers;\n",
        ref_code="SELECT LOWER(email) AS email, COUNT(*) AS cnt\nFROM customers\nGROUP BY LOWER(email)\nHAVING COUNT(*) > 1;",
        explanation="Groups by normalized email and uses HAVING COUNT(*) > 1 to return duplicates.",
        tests=[], edges=["Case sensitivity in emails"], criteria=["GROUP BY + HAVING COUNT(*) > 1"], diff="BASIC", cat="SQL Data Quality", skill="SQL",
    ),
    _cqa(
        "SQL – Customers Without Any Orders",
        "Write a SQL query to list all customers from `customers(id, name)` who have never placed an order in `orders(id, customer_id)`.",
        inp="customers, orders", out="id, name",
        constraints="Use LEFT JOIN or NOT EXISTS.",
        lang="sql_postgresql", langs=("sql_postgresql", "sql_mysql", "sql_sqlserver"),
        starter="SELECT c.id, c.name FROM customers c;\n",
        ref_code="SELECT c.id, c.name\nFROM customers c\nLEFT JOIN orders o ON o.customer_id = c.id\nWHERE o.id IS NULL;",
        explanation="LEFT JOIN keeps all customers and filtering WHERE o.id IS NULL isolates those with zero orders.",
        tests=[], edges=["NULL customer_id in orders"], criteria=["LEFT JOIN + IS NULL or NOT EXISTS"], diff="BASIC", cat="SQL Joins", skill="SQL",
    ),
    _cqa(
        "SQL – Running Total of Daily Sales",
        "Write a SQL query to compute daily revenue and cumulative running total revenue ordered by `sale_date`.",
        inp="daily_sales(sale_date, revenue)", out="sale_date, revenue, running_total",
        constraints="Use SUM() OVER (ORDER BY sale_date).",
        lang="sql_postgresql", langs=("sql_postgresql", "sql_mysql", "sql_sqlserver"),
        starter="SELECT sale_date, revenue FROM daily_sales;\n",
        ref_code="SELECT sale_date, revenue,\n       SUM(revenue) OVER (ORDER BY sale_date) AS running_total\nFROM daily_sales\nORDER BY sale_date;",
        explanation="Window SUM ordered by sale_date computes cumulative totals without self-joins.",
        tests=[], edges=["Multiple rows on same date"], criteria=["Window SUM OVER ORDER BY"], diff="INTERMEDIATE", cat="SQL Window Functions", skill="SQL",
    ),
    _cqa(
        "SQL – Month-over-Month Revenue Growth %",
        "Write a SQL query using `LAG()` to calculate month-over-month revenue growth percentage from `monthly_revenue(month_start, revenue)`.",
        inp="monthly_revenue(month_start, revenue)", out="month_start, revenue, prev_rev, mom_growth_pct",
        constraints="Avoid division by zero when previous month revenue is 0 or NULL.",
        lang="sql_postgresql", langs=("sql_postgresql", "sql_mysql", "sql_sqlserver"),
        starter="SELECT month_start, revenue FROM monthly_revenue;\n",
        ref_code="WITH m AS (\n  SELECT month_start, revenue, LAG(revenue) OVER (ORDER BY month_start) AS prev_rev\n  FROM monthly_revenue\n)\nSELECT month_start, revenue, prev_rev,\n       ROUND(100.0 * (revenue - prev_rev) / NULLIF(prev_rev, 0), 2) AS mom_growth_pct\nFROM m;",
        explanation="Uses LAG() to fetch prior month revenue and NULLIF(prev_rev, 0) to safely compute % change.",
        tests=[], edges=["First month has NULL prev_rev", "Zero prior revenue"], criteria=["LAG + NULLIF"], diff="INTERMEDIATE", cat="SQL Analytics", skill="SQL",
    ),
    _cqa(
        "DAX – Year-over-Year Sales Growth %",
        "Write a DAX measure `YoY Sales Growth %` comparing `[Total Sales]` against the same period last year.",
        inp="FactSales[Amount], DimDate[Date]", out="Percentage growth vs prior year",
        constraints="Use CALCULATE, SAMEPERIODLASTYEAR, and DIVIDE.",
        lang="sql_sqlserver", langs=("sql_sqlserver", "python"),
        starter="-- Write your DAX measure:\nYoY Sales Growth % = \n",
        ref_code="YoY Sales Growth % =\nVAR PriorYearSales = CALCULATE([Total Sales], SAMEPERIODLASTYEAR(DimDate[Date]))\nRETURN DIVIDE([Total Sales] - PriorYearSales, PriorYearSales, BLANK())",
        explanation="Uses SAMEPERIODLASTYEAR inside CALCULATE and DIVIDE for safe zero-handling.",
        tests=[], edges=["Blank prior year returns BLANK"], criteria=["CALCULATE + SAMEPERIODLASTYEAR + DIVIDE"], diff="INTERMEDIATE", cat="Power BI DAX", skill="DAX",
    ),
    _cqa(
        "Python – Moving Average Calculation",
        "Write a Python function `solve(values, k)` returning the `k`-period simple moving average list rounded to 2 decimals.",
        inp="values = [10, 20, 30, 40, 50], k = 3", out="[20.0, 30.0, 40.0]",
        constraints="Return [] if len(values) < k.",
        lang="python", langs=("python",),
        starter="def solve(values, k):\n    return []\n",
        ref_code="def solve(values, k):\n    if k <= 0 or len(values) < k: return []\n    s = sum(values[:k])\n    out = [round(s / k, 2)]\n    for i in range(k, len(values)):\n        s += values[i] - values[i - k]\n        out.append(round(s / k, 2))\n    return out",
        explanation="Uses an O(n) sliding window sum to compute each k-period average.",
        tests=[{"input": [[10, 20, 30, 40, 50], 3], "expected": [20.0, 30.0, 40.0]}],
        edges=["len(values) < k"], criteria=["O(n) sliding window"], diff="BASIC", cat="Analytics (Python)", skill="Python",
    ),
    _cqa(
        "Python – Group Sales by Region",
        "Write a Python function `solve(rows)` that aggregates total `sales` per `region` from a list of dicts.",
        inp='[{"region": "North", "sales": 100}, {"region": "North", "sales": 50}, {"region": "South", "sales": 80}]', out='{"North": 150, "South": 80}',
        constraints="Skip None sales values.",
        lang="python", langs=("python",),
        starter="def solve(rows):\n    return {}\n",
        ref_code="def solve(rows):\n    out = {}\n    for r in rows or []:\n        reg, s = r.get('region'), r.get('sales')\n        if reg and s is not None: out[reg] = out.get(reg, 0) + s\n    return out",
        explanation="Accumulates numeric sales into a dictionary keyed by region.",
        tests=[{"input": [[{"region": "North", "sales": 100}, {"region": "North", "sales": 50}, {"region": "South", "sales": 80}]], "expected": {"North": 150, "South": 80}}],
        edges=["Missing sales value", "Empty input"], criteria=["Safe null handling"], diff="BASIC", cat="Data Aggregation", skill="Python",
    ),
    _cqa(
        "Python – Detect Outliers with IQR",
        "Write a Python function `solve(values)` that returns values outside `[Q1 - 1.5*IQR, Q3 + 1.5*IQR]` using sorted quartiles.",
        inp="[10, 12, 11, 13, 12, 100]", out="[100]",
        constraints="Return list of outlier values.",
        lang="python", langs=("python",),
        starter="def solve(values):\n    return []\n",
        ref_code="def solve(values):\n    s = sorted(values)\n    n = len(s)\n    if n < 4: return []\n    q1, q3 = s[n // 4], s[(3 * n) // 4]\n    iqr = q3 - q1\n    lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr\n    return [x for x in values if x < lo or x > hi]",
        explanation="Computes Q1, Q3, and IQR bounds, then filters points outside the fences.",
        tests=[{"input": [[10, 12, 11, 13, 12, 100]], "expected": [100]}],
        edges=["Small list < 4 elements"], criteria=["IQR fence calculation"], diff="INTERMEDIATE", cat="Statistics (Python)", skill="Python",
    ),
    _cqa(
        "SQL – Top Customer per Region",
        "Write a SQL query returning the highest-spending customer in each region from `orders(customer_id, region, amount)`.",
        inp="orders(customer_id, region, amount)", out="region, customer_id, total_spend",
        constraints="Aggregate per customer+region first, then rank.",
        lang="sql_postgresql", langs=("sql_postgresql", "sql_mysql", "sql_sqlserver"),
        starter="SELECT region, customer_id, SUM(amount) FROM orders;\n",
        ref_code="WITH agg AS (\n  SELECT region, customer_id, SUM(amount) AS total_spend\n  FROM orders GROUP BY region, customer_id\n), ranked AS (\n  SELECT *, ROW_NUMBER() OVER (PARTITION BY region ORDER BY total_spend DESC) AS rn FROM agg\n)\nSELECT region, customer_id, total_spend FROM ranked WHERE rn = 1;",
        explanation="First sums spend by region and customer, then picks rank 1 per region via ROW_NUMBER().",
        tests=[], edges=["Multiple orders per customer"], criteria=["Two-step CTE aggregation + ranking"], diff="INTERMEDIATE", cat="SQL Analytics", skill="SQL",
    ),
    _cqa(
        "SQL – Cohort Retention First Purchase",
        "Write a SQL query finding each customer's first purchase date and total lifetime orders.",
        inp="orders(order_id, customer_id, order_date)", out="customer_id, first_order_date, total_orders",
        constraints="Use MIN(order_date) and COUNT(*).",
        lang="sql_postgresql", langs=("sql_postgresql", "sql_mysql", "sql_sqlserver"),
        starter="SELECT customer_id FROM orders;\n",
        ref_code="SELECT customer_id, MIN(order_date) AS first_order_date, COUNT(*) AS total_orders\nFROM orders GROUP BY customer_id;",
        explanation="Groups by customer_id to compute earliest order date and order count.",
        tests=[], edges=["Single-order customers"], criteria=["MIN + COUNT + GROUP BY"], diff="BASIC", cat="SQL Aggregation", skill="SQL",
    ),
    _cqa(
        "SQL – Delete Duplicate Rows Keeping Lowest ID",
        "Write a SQL query to identify or delete duplicate email rows in `users(id, email)` keeping only the row with the smallest `id`.",
        inp="users(id, email)", out="Duplicates removed keeping MIN(id)",
        constraints="Safe join or window DELETE.",
        lang="sql_postgresql", langs=("sql_postgresql", "sql_mysql", "sql_sqlserver"),
        starter="DELETE FROM users;\n",
        ref_code="DELETE FROM users\nWHERE id NOT IN (\n  SELECT MIN(id) FROM users GROUP BY LOWER(email)\n);",
        explanation="Keeps MIN(id) per normalized email and removes higher duplicate IDs.",
        tests=[], edges=["Case differences in email"], criteria=["Preserves MIN(id) per email"], diff="INTERMEDIATE", cat="SQL Data Cleaning", skill="SQL",
    ),
    _cqa(
        "Python – Normalize Phone Numbers",
        "Write a Python function `solve(phones)` that strips non-digits from each phone string and keeps valid 10-digit numbers.",
        inp='["+1 (555) 123-4567", "9876543210", "123"]', out='["9876543210"]',
        constraints="Return last 10 digits if 10+ digits? Keep exact 10-digit strings.",
        lang="python", langs=("python",),
        starter="def solve(phones):\n    return []\n",
        ref_code="import re\ndef solve(phones):\n    out = []\n    for p in phones or []:\n        d = re.sub(r'\\D', '', p or '')\n        if len(d) == 10: out.append(d)\n    return out",
        explanation="Strips non-digit characters with regex and validates exact 10-digit length.",
        tests=[{"input": [["(555) 123-4567", "9876543210", "123"]], "expected": ["5551234567", "9876543210"]}],
        edges=["None values", "Too short or too long"], criteria=["Regex cleanup + length check"], diff="BASIC", cat="Data Cleaning (Python)", skill="Python",
    ),
    _cqa(
        "Python – Percent Contribution by Category",
        "Write a Python function `solve(items)` taking `[{'cat': str, 'val': float}]` and returning `{cat: pct}` rounded to 1 decimal.",
        inp='[{"cat": "A", "val": 75}, {"cat": "B", "val": 25}]', out='{"A": 75.0, "B": 25.0}',
        constraints="Handle zero total safely.",
        lang="python", langs=("python",),
        starter="def solve(items):\n    return {}\n",
        ref_code="def solve(items):\n    totals = {}\n    for it in items or []:\n        totals[it['cat']] = totals.get(it['cat'], 0) + (it.get('val') or 0)\n    grand = sum(totals.values())\n    return {k: round(100.0 * v / grand, 1) if grand else 0.0 for k, v in totals.items()}",
        explanation="Aggregates category sums, computes grand total, and calculates percentage shares safely.",
        tests=[{"input": [[{"cat": "A", "val": 75}, {"cat": "B", "val": 25}]], "expected": {"A": 75.0, "B": 25.0}}],
        edges=["Zero total"], criteria=["Zero-division safe percentage"], diff="BASIC", cat="Analytics (Python)", skill="Python",
    ),
    _cqa(
        "SQL – 7-Day Rolling Revenue & Month-over-Month Growth",
        "Write a SQL query on `daily_sales(sale_date DATE, revenue NUMERIC)` returning `sale_date`, `revenue`, 7-day rolling sum (`rolling_7d`), and previous-day delta (`dod_delta`) using window functions.",
        inp="daily_sales rows", out="sale_date, revenue, rolling_7d, dod_delta",
        constraints="Use standard SQL window frames (`ROWS BETWEEN 6 PRECEDING AND CURRENT ROW` and `LAG`).",
        lang="sql", langs=("sql", "sql_postgresql"),
        starter="SELECT sale_date, revenue\nFROM daily_sales\nORDER BY sale_date;",
        ref_code=(
            "SELECT sale_date, revenue,\n"
            "       SUM(revenue) OVER (ORDER BY sale_date ROWS BETWEEN 6 PRECEDING AND CURRENT ROW) AS rolling_7d,\n"
            "       revenue - COALESCE(LAG(revenue) OVER (ORDER BY sale_date), 0) AS dod_delta\n"
            "FROM daily_sales\nORDER BY sale_date;"
        ),
        explanation="Combines a framed window aggregation for rolling 7-day totals with LAG for day-over-day comparison.",
        tests=[], edges=["First day has NULL LAG -> COALESCE to 0", "Sparse dates"],
        criteria=["Correct ROWS BETWEEN 6 PRECEDING frame", "Handles NULL on first row"],
        diff="ADVANCED", cat="SQL (PostgreSQL)", skill="SQL",
    ),
    _cqa(
        "SQL – Cohort Retention & Top-N Per Group",
        "Given `orders(order_id, customer_id, category, amount, created_at)`, write a SQL query to return the top 2 highest-spending customers per `category` using `DENSE_RANK()`.",
        inp="orders rows", out="category, customer_id, total_spend, rnk",
        constraints="Include ties via `DENSE_RANK()` and exclude NULL categories.",
        lang="sql", langs=("sql", "sql_postgresql"),
        starter="WITH spend AS (\n  -- aggregate per category, customer_id\n)\nSELECT * FROM spend;",
        ref_code=(
            "WITH spend AS (\n"
            "  SELECT category, customer_id, SUM(amount) AS total_spend\n"
            "  FROM orders WHERE category IS NOT NULL\n"
            "  GROUP BY category, customer_id\n"
            "), ranked AS (\n"
            "  SELECT category, customer_id, total_spend,\n"
            "         DENSE_RANK() OVER (PARTITION BY category ORDER BY total_spend DESC) AS rnk\n"
            "  FROM spend\n"
            ")\nSELECT category, customer_id, total_spend, rnk FROM ranked WHERE rnk <= 2;"
        ),
        explanation="Aggregates spend per category and customer in a CTE, then partitions DENSE_RANK by category to handle ties cleanly.",
        tests=[], edges=["Tied top spenders", "NULL category excluded"],
        criteria=["CTE aggregation before ranking", "DENSE_RANK PARTITION BY category"],
        diff="ADVANCED", cat="SQL (PostgreSQL)", skill="SQL",
    ),
]


def get_realistic_coding_for_role(role_title: str, *, skills: list[str] | None = None) -> list[RealisticCodingQA]:
    """Return deduplicated, role-relevant realistic coding / practical technical problems."""
    t = (role_title or "").lower()
    sk_blob = " ".join(str(s).lower() for s in (skills or []))
    packs: list[list[RealisticCodingQA]] = []

    if "python" in t:
        packs.append(PYTHON_CODING_QA)
    elif "java" in t:
        packs.append(JAVA_CODING_QA)
    elif "react" in t or "frontend" in t or "node" in t or "full stack" in t or "fullstack" in t:
        packs.extend([REACT_NODE_CODING_QA, PYTHON_CODING_QA[:2]])
    elif "data analyst" in t or "power bi" in t or "sql" in t or "business analyst" in t:
        packs.append(DATA_ANALYST_CODING_QA)
    elif "data engineer" in t or "etl" in t:
        packs.extend([DATA_ANALYST_CODING_QA, PYTHON_CODING_QA[:2]])
    elif "data scientist" in t or "machine learning" in t or "ml " in t:
        packs.extend([PYTHON_CODING_QA[:3], DATA_ANALYST_CODING_QA[2:]])
    elif "test" in t or "qa" in t or "devops" in t or "sre" in t:
        packs.extend([PYTHON_CODING_QA[:3]])
    else:
        if "java" in sk_blob:
            packs.append(JAVA_CODING_QA)
        if "sql" in sk_blob or "power bi" in sk_blob:
            packs.append(DATA_ANALYST_CODING_QA)
        if "react" in sk_blob or "node" in sk_blob:
            packs.append(REACT_NODE_CODING_QA)
        if not packs or "python" in sk_blob:
            packs.append(PYTHON_CODING_QA)

    seen: set[str] = set()
    out: list[RealisticCodingQA] = []
    for p in packs:
        for item in p:
            k = item.question.lower().strip()
            if k not in seen:
                seen.add(k)
                out.append(item)
    return out

