import MCPConnect, { type MCPConnectProps } from "./mcp_connect";
import { LAZY_MCP_CONNECTOR } from "./lazy_mcp_connector";

export default function LazyMCPConnect({
  accessToken,
  currentServerAccessGroups,
}: Pick<MCPConnectProps, "accessToken" | "currentServerAccessGroups">) {
  return (
    <MCPConnect
      accessToken={accessToken}
      currentServerAccessGroups={currentServerAccessGroups}
      connector={LAZY_MCP_CONNECTOR}
    />
  );
}
