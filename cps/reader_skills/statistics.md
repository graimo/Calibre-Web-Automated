# Analyze the reader's library and activity

Use activity for month/year/all summaries. Use query_data for questions needing counts, joins or comparisons.
Inspect the supplied query_tables schema. SQL is one read-only SELECT over the reader-scoped snapshot.
Use LIMIT for details. Preserve the reader's filters and identify the period and units.
Aggregate reading and highlights separately before joining to avoid multiplying counts or seconds.
Calibre ratings are 0–10. Matching reading events to catalog titles is approximate; say when the data is incomplete.
Do not manufacture reading activity from a book merely being present in the library.
