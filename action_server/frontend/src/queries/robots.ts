import { useQuery } from "@tanstack/react-query";
import type { RobotCatalogResponseAPI } from "@/shared/types";

export const useRobotCatalog = () => {
  return useQuery<RobotCatalogResponseAPI, Error>({
    queryKey: ["robotCatalog"],
    queryFn: async () => {
      const response = await fetch("/api/robots/catalog");
      if (!response.ok) {
        throw new Error(
          `Failed to fetch robot catalog: ${response.statusText}`,
        );
      }
      return response.json();
    },
  });
};
