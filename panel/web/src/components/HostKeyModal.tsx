import { Alert, Button, Group, Loader, Modal, Stack, Text } from "@mantine/core";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../api/client";
import { keys, useAction } from "../api/hooks";
import type { HostKeyInspection, HostKeyTarget } from "../api/types";
import { ErrorAlert } from "./ErrorAlert";

type AcceptResult = { target: HostKeyTarget; host_key: string; fingerprint: string; job_id: number; connection_revision: string };
type AcceptBody = {
  target: HostKeyTarget; expected_host: string; expected_port: number; expected_fingerprint: string; expected_revision: string;
};

/** Compares the key the panel pins for one SSH hop with the key that hop presents right now. Accepting is
 * bound to the endpoint and fingerprint the admin actually saw, so a key swapped in between is refused. */
export function HostKeyModal({ serverId, target, onClose, onAccepted }: {
  serverId: number;
  target: HostKeyTarget | null;
  onClose: () => void;
  onAccepted: (jobId: number) => void;
}) {
  const { t } = useTranslation();
  const [data, setData] = useState<HostKeyInspection | null>(null);
  const [inspectError, setInspectError] = useState<unknown>(null);
  const [loading, setLoading] = useState(false);
  const [nonce, setNonce] = useState(0);

  const accept = useAction(
    (body: AcceptBody) => api<AcceptResult>(`/api/admin/servers/${serverId}/host-key/accept`, { method: "POST", body }),
    [keys.server(serverId), keys.servers],
    (res) => {
      onAccepted(res.job_id);
      onClose();
    },
  );

  // Inspect on every open rather than from a cache: the point of the check is what the hop presents now.
  useEffect(() => {
    accept.reset();
    if (target === null) {
      setData(null);
      setInspectError(null);
      return;
    }
    let alive = true;
    setLoading(true);
    setData(null);
    setInspectError(null);
    api<HostKeyInspection>(`/api/admin/servers/${serverId}/host-key/inspect`, { method: "POST", body: { target } })
      .then((d) => {
        if (alive) setData(d);
      })
      .catch((e: unknown) => {
        if (alive) setInspectError(e);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [serverId, target, nonce]);

  const jump = target === "jump";
  const needsAccept = !!data && (data.changed || !data.current_host_key);

  return (
    <Modal opened={target !== null} onClose={onClose} size="lg"
      title={jump ? t("admin.jump_host_key_review") : t("admin.host_key_review")}>
      <Stack>
        <ErrorAlert error={inspectError || accept.error} />
        {loading && (
          <Group gap="xs">
            <Loader size="xs" />
            <Text size="sm">{t("common.loading")}</Text>
          </Group>
        )}
        {data && (
          <>
            <Text size="sm" fw={500}>{`${data.host}:${data.port}`}</Text>
            <Text size="sm">{`${t("admin.host_key_current")}: ${data.current_fingerprint ?? t("common.none")}`}</Text>
            <Text size="sm">{`${t("admin.host_key_observed")}: ${data.observed_fingerprint}`}</Text>
            {needsAccept ? (
              <Alert color="red">
                <Stack gap="xs">
                  <Text size="sm">
                    {jump ? t("admin.jump_host_key_accept_warning") : t("admin.host_key_accept_warning")}
                  </Text>
                  <Group>
                    <Button size="xs" color="red" loading={accept.isPending}
                      onClick={() => accept.mutate({
                        target: data.target, expected_host: data.host, expected_port: data.port,
                        expected_fingerprint: data.observed_fingerprint, expected_revision: data.connection_revision,
                      })}>
                      {t("admin.accept_host_key")}
                    </Button>
                  </Group>
                </Stack>
              </Alert>
            ) : (
              <Alert color="teal">{t("admin.host_key_matches")}</Alert>
            )}
          </>
        )}
        <Group justify="flex-end">
          <Button variant="default" loading={loading} onClick={() => setNonce((n) => n + 1)}>
            {t("common.refresh")}
          </Button>
          <Button variant="default" onClick={onClose}>{t("common.close")}</Button>
        </Group>
      </Stack>
    </Modal>
  );
}
