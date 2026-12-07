import { useCallback } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { BASE } from "../base";

export type LocalNodeEngine = "muse" | "workflow";

async function fetchNodeEngines(): Promise<Record<string, LocalNodeEngine>> {
  const res = await fetch(`${BASE}/node-engines`);
  if (!res.ok) return {};
  const json = (await res.json().catch(() => ({}))) as {
    nodeEngines?: Record<string, LocalNodeEngine>;
  };
  return json.nodeEngines ?? {};
}

export function useNodeEngines() {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: ["node-engines"],
    queryFn: fetchNodeEngines,
    staleTime: 10_000,
  });

  const nodeEngines = query.data ?? {};

  const effectiveEngineFor = useCallback(
    (nodeId: string, defaultEngine: LocalNodeEngine = "muse"): LocalNodeEngine => {
      const explicit = nodeEngines[nodeId];
      if (explicit === "muse" || explicit === "workflow") return explicit;
      return defaultEngine;
    },
    [nodeEngines],
  );

  const setNodeEngine = useCallback(
    async (nodeId: string, engine: LocalNodeEngine) => {
      queryClient.setQueryData<Record<string, LocalNodeEngine>>(
        ["node-engines"],
        (prev) => ({ ...(prev ?? {}), [nodeId]: engine }),
      );
      const res = await fetch(`${BASE}/node-engines`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ nodeId, engine }),
      });
      if (!res.ok) {
        await queryClient.invalidateQueries({ queryKey: ["node-engines"] });
      }
    },
    [queryClient],
  );

  return { nodeEngines, effectiveEngineFor, setNodeEngine };
}

export function buildNodeEngineOptions(): { value: LocalNodeEngine; label: string }[] {
  return [
    { value: "muse", label: "Muse 桥（默认）" },
    { value: "workflow", label: "Comfyui" },
  ];
}
