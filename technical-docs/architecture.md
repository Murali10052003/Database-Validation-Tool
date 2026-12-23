# Architecture

- **Adapters** produce canonical models from a live database, and are the only place
  database-specific SQL lives.
- **Normalization** collapses database-specific types, identifiers and defaults
  into database-independent logical forms.
- **Comparison / validators** operate purely on canonical models and normalized
  values — they never touch a database directly except through the adapter interface.
- **Discovery** builds canonical models the engine and validators consume.
- **Reporting** aggregates `ValidationResult`s into a `ValidationReport`.
