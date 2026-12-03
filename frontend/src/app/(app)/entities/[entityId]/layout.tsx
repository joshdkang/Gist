"use client";

import { useParams } from "next/navigation";

import { ChatWindow } from "@/components/ChatWindow";
import { ChatPageProvider } from "@/lib/chatPage";
import { useEntity } from "@/lib/queries";

/**
 * Every page of one entity. The chat window lives here rather than on a page, so the conversation,
 * and an answer still being written, carry on as the user moves between the entity's pages. It
 * appears once the entity has themes to ask about.
 */
export default function EntityLayout({ children }: { children: React.ReactNode }) {
  const { entityId } = useParams<{ entityId: string }>();
  const { data: entity } = useEntity(entityId);
  return (
    <ChatPageProvider>
      {children}
      {entity && entity.theme_count > 0 && <ChatWindow key={entityId} entityId={entityId} entityName={entity.name} />}
    </ChatPageProvider>
  );
}
