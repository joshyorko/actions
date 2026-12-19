import "@testing-library/jest-dom/vitest";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Action } from "@/shared/types";
import { ActionIdentityDetails } from "../src/core/pages/ActionIdentityDetails";

const action = {
    id: "action-uuid-1",
} as Action;

describe("ActionIdentityDetails", () => {
    it("shows the server supplied action and package identities", () => {
        render(
            <ActionIdentityDetails
                action={action}
                packageId="package-uuid-2"
            />,
        );

        const identity = screen.getByLabelText("Action identity");
        expect(identity).toHaveTextContent("Action ID");
        expect(identity).toHaveTextContent("action-uuid-1");
        expect(identity).toHaveTextContent("Package ID");
        expect(identity).toHaveTextContent("package-uuid-2");
    });
});
