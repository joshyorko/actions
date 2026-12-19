import type { Action } from "@/shared/types";

type Props = {
    action: Action;
    packageId: string;
};

export const ActionIdentityDetails = ({ action, packageId }: Props) => (
    <dl
        aria-label="Action identity"
        className="grid gap-2 text-sm sm:grid-cols-2"
    >
        <div>
            <dt className="text-muted-foreground">Action ID</dt>
            <dd className="break-all font-mono">{action.id}</dd>
        </div>
        <div>
            <dt className="text-muted-foreground">Package ID</dt>
            <dd className="break-all font-mono">{packageId}</dd>
        </div>
    </dl>
);
