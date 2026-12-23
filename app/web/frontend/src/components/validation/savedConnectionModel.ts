import type { ConnectionInput, DatabaseType } from "../../api/types";
import type { SavedConnection } from "../../data/savedConnections";

export const connectionEngineNames: Record<DatabaseType, string> = {
  oracle: "Oracle", mysql: "MySQL", sqlserver: "SQL Server",
  azure_postgresql: "PostgreSQL", azure_sql: "Azure SQL", azure_mysql: "Azure MySQL",
};

export function matchesConnection(saved: SavedConnection, current: Partial<ConnectionInput>): boolean {
  return saved.type === current.type && saved.host.toLowerCase() === (current.host ?? "").toLowerCase() &&
    (saved.port ?? null) === (current.port ?? null) &&
    (saved.database ?? "") === (current.database ?? "") &&
    (saved.service ?? "") === (current.service ?? "") && saved.username === current.username &&
    saved.auth_method === current.auth_method && saved.ssl === current.ssl;
}

// The list keeps its saved order: selecting a connection must not move its row.
export function visibleConnections(saved: SavedConnection[], query: string, engine: string): SavedConnection[] {
  const search = query.trim().toLowerCase();
  return saved.filter(connection => (engine === "all" || engine === connection.type) &&
    [connectionEngineNames[connection.type], connection.label, connection.host, connection.database, connection.service, connection.username]
      .some(value => value?.toLowerCase().includes(search)));
}