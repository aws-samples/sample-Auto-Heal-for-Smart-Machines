import { ReactNode } from "react";
import AppLayout from "@cloudscape-design/components/app-layout";
import TopNavigation from "@cloudscape-design/components/top-navigation";
import { config } from "../config";
import { useStore } from "../store";

/**
 * Cloudscape shell for the AMR control surface — matches the SmartMachines look
 * (TopNavigation + AppLayout, dark mode). Deliberately minimal: the AMR is a
 * single cohesive control experience, so there is no multi-item side nav here.
 * In Phase 1 this content mounts inside the SmartMachines Shell instead.
 */
export default function Shell({ children, embedded = false }: { children: ReactNode; embedded?: boolean }) {
  const setSession = useStore((s) => s.setSession);

  return (
    <>
      {/* Embedded in SmartMachines: the parent app provides the header and sign-out. */}
      {!embedded && (
      <TopNavigation
        identity={{ href: "#", title: config.appTitle }}
        utilities={[
          {
            type: "button",
            text: "Sign out",
            iconName: "external",
            onClick: () => setSession(null),
          },
        ]}
      />
      )}
      <AppLayout
        navigationHide
        toolsHide
        content={children}
        contentType="default"
      />
    </>
  );
}
