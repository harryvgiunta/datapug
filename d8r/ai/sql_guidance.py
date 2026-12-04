"""Style instructions shared by chat and tool-free SQL completion."""

SQL_ALIAS_GUIDANCE = (
    "When generating or editing SQL, give every FROM or JOIN input a short, meaningful alias distinct "
    "in its scope, including tables, views, CTE references, derived tables and table functions. "
    "For example, use orders AS o and order_items AS oi; qualify their columns as o.id and oi.order_id "
    "where the dialect permits. Keep CTE names concise. Give new output fields, including calculated "
    "expressions, short, readable AS aliases. In edits, reuse aliases already in scope. Preserve requested "
    "and existing output column names, model contracts, object names and SQL semantics; do not rename "
    "unrelated code for style."
)
