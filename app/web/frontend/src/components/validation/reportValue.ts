export function reportValue(value: unknown): string {
  if (value === null || value === undefined) return "Not recorded";
  if (value === "") return '""';
  return typeof value === "object" ? JSON.stringify(value, null, 2) : String(value);
}

/** "Present"/"Missing" for an existence check's boolean source/target value; null otherwise. */
export function presenceText(value: unknown): string | null {
  return typeof value === "boolean" ? (value ? "Present" : "Missing") : null;
}