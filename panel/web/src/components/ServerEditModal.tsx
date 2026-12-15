import { Button, Group, Modal, Stack } from "@mantine/core";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../api/client";
import { keys, useAction } from "../api/hooks";
import type { ServerInfo, ServerPatchResult } from "../api/types";
import { ErrorAlert } from "./ErrorAlert";
import {
  buildServerPatch, EMPTY_SERVER, ServerFields, serverToFields, type ServerFieldValues, type ServerPatchBody,
} from "./ServerFields";

/** Editing every server parameter, including the SSH jump host and the client relay address.
 * Only the changed fields are sent, and a queued reconcile job is handed back to the caller. */
export function ServerEditModal({ server, onClose, onSaved }: {
  server: ServerInfo | null;
  onClose: () => void;
  onSaved?: (res: ServerPatchResult) => void;
}) {
  const { t } = useTranslation();
  const [base, setBase] = useState<ServerInfo | null>(null);
  const [form, setForm] = useState<ServerFieldValues>(EMPTY_SERVER);
  const id = server?.id;
  const save = useAction(
    (body: ServerPatchBody) => api<ServerPatchResult>(`/api/admin/servers/${id}`, { method: "PATCH", body }),
    id === undefined ? [] : [keys.server(id), keys.servers, ["admin", "server", id, "load"]],
    (res) => {
      onSaved?.(res);
      setForm(EMPTY_SERVER);
      onClose();
    },
  );

  // Each open starts from the loaded server; a previous attempt's error must not linger into the next one.
  // Keep `base` frozen to the hydrated snapshot too: a background refetch updating another field must not
  // make our Save overwrite that field with a stale value or miss our own diff.
  const hydratedFor = useRef<number | null>(null);
  useEffect(() => {
    if (!server) {
      // Closing wipes any typed password/key so no plaintext secret lingers in state after the modal is gone.
      hydratedFor.current = null;
      setBase(null);
      setForm(EMPTY_SERVER);
      save.reset();
      return;
    }
    if (hydratedFor.current === server.id) return;
    hydratedFor.current = server.id;
    setBase(server);
    setForm(serverToFields(server));
    save.reset();
  }, [server]);

  const plan = base ? buildServerPatch(base, form) : null;

  function submit(e: FormEvent) {
    e.preventDefault();
    if (plan?.valid) save.mutate(plan.body);
  }

  return (
    <Modal opened={server !== null} onClose={onClose} title={t("admin.edit_server")} size="lg">
      {server && base && plan && (
        <form onSubmit={submit}>
          <Stack>
            <ErrorAlert error={save.error} />
            <ServerFields mode="edit" initial={base} value={form} onChange={setForm}
              jumpHostError={plan.jumpHostRequiredError ? t("admin.ssh_jump_host_required") : undefined}
              jumpCredsRequired={plan.jumpCredsMissing} hostChangesClientAddress={plan.hostChangesClientAddress}
              clientHostChanged={plan.clientHostChanged} />
            <Group justify="flex-end">
              <Button type="submit" loading={save.isPending}
                disabled={!plan.valid || Object.keys(plan.body).length === 0}>
                {t("common.save")}
              </Button>
            </Group>
          </Stack>
        </form>
      )}
    </Modal>
  );
}
