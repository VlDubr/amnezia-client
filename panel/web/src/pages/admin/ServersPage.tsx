import { Anchor, Badge, Button, Group, Modal, ScrollArea, Stack, Table, Text, Title } from "@mantine/core";
import { useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router";
import { api } from "../../api/client";
import { keys, useAction, useServers } from "../../api/hooks";
import type { ServerInfo } from "../../api/types";
import { LoadBadge } from "../../components/LoadBadge";
import { ErrorAlert } from "../../components/ErrorAlert";
import { JobStatus } from "../../components/JobStatus";
import { ServerEditModal } from "../../components/ServerEditModal";
import { EMPTY_SERVER, normalizeHost, ServerFields, type ServerFieldValues } from "../../components/ServerFields";
import { formatDateTime } from "../../lib/format";

export default function ServersPage() {
  const { t, i18n } = useTranslation();
  const servers = useServers();
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<ServerInfo | null>(null);
  const [form, setForm] = useState<ServerFieldValues>(EMPTY_SERVER);
  const [jobId, setJobId] = useState<number | null>(null);

  const jumpHost = normalizeHost(form.ssh_jump_host);
  const jumpCredsMissing = jumpHost !== "" && form.ssh_jump_password === "" && form.ssh_jump_key.trim() === "";
  const ready = form.name.trim() !== "" && normalizeHost(form.host) !== "" && form.ssh_user.trim() !== ""
    && form.ssh_port !== ""
    && (jumpHost === "" || (form.ssh_jump_port !== "" && form.ssh_jump_user.trim() !== "" && !jumpCredsMissing));

  const add = useAction(
    () => {
      const jump = jumpHost
        ? {
            host: jumpHost, port: form.ssh_jump_port, user: form.ssh_jump_user.trim(),
            password: form.ssh_jump_password || null, private_key: form.ssh_jump_key || null,
          }
        : null;
      return api<{ server: ServerInfo; job_id: number }>("/api/admin/servers", {
        method: "POST",
        body: {
          name: form.name.trim(), host: normalizeHost(form.host), ssh_port: form.ssh_port, ssh_user: form.ssh_user.trim(),
          ssh_password: form.ssh_password || null,
          ssh_private_key: form.ssh_private_key || null,
          enabled_for_users: form.enabled_for_users,
          client_host: normalizeHost(form.client_host) || null,
          ssh_jump: jump,
        },
      });
    },
    [keys.servers],
    (res) => {
      setAdding(false);
      setForm(EMPTY_SERVER);
      setJobId(res.job_id);
    },
  );

  function submit(e: FormEvent) {
    e.preventDefault();
    add.mutate();
  }

  return (
    <Stack>
      <Group justify="space-between">
        <Title order={2}>{t("admin.servers")}</Title>
        <Button
          onClick={() => {
            add.reset();
            setForm(EMPTY_SERVER);
            setAdding(true);
          }}
        >
          {t("admin.add_server")}
        </Button>
      </Group>
      <JobStatus jobId={jobId} />
      <ErrorAlert error={servers.error} />
      {servers.data?.length === 0 && <Text c="dimmed">{t("admin.no_servers")}</Text>}
      {!!servers.data?.length && (
        <ScrollArea>
          <Table striped highlightOnHover miw={640}>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("admin.server_name")}</Table.Th>
                <Table.Th>{t("admin.host")}</Table.Th>
                <Table.Th>{t("admin.containers")}</Table.Th>
                <Table.Th>{t("admin.configs_count")}</Table.Th>
                <Table.Th>{t("admin.last_ok")}</Table.Th>
                <Table.Th>{t("common.actions")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {servers.data.map((s) => (
                <Table.Tr key={s.id}>
                  <Table.Td>
                    <Anchor component={Link} to={`/admin/servers/${s.id}`}>
                      {s.name}
                    </Anchor>
                    {!s.enabled_for_users && (
                      <Badge ml="xs" size="xs" color="gray">
                        off
                      </Badge>
                    )}
                    <Group mt={4}>
                      <LoadBadge level={s.load} size="xs" />
                    </Group>
                  </Table.Td>
                  <Table.Td>{s.host}</Table.Td>
                  <Table.Td>
                    <Group gap={4}>
                      {s.containers.map((c) => (
                        <Badge key={c.container} variant="light">
                          {c.title}
                        </Badge>
                      ))}
                    </Group>
                  </Table.Td>
                  <Table.Td>{s.configs_count}</Table.Td>
                  <Table.Td>
                    <Text size="sm">{formatDateTime(s.last_ok_at, i18n.language)}</Text>
                    {s.last_error && (
                      <Text size="xs" c="red">
                        {s.last_error}
                      </Text>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Button size="xs" variant="light" onClick={() => setEditing(s)}>
                      {t("common.edit")}
                    </Button>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </ScrollArea>
      )}

      <Modal opened={adding} onClose={() => { setAdding(false); setForm(EMPTY_SERVER); add.reset(); }}
        title={t("admin.add_server")} size="lg">
        <form onSubmit={submit}>
          <Stack>
            <ErrorAlert error={add.error} />
            <ServerFields mode="create" value={form} onChange={setForm} jumpCredsRequired={jumpCredsMissing} />
            <Group justify="flex-end">
              <Button type="submit" loading={add.isPending} disabled={!ready}>
                {t("admin.add_server")}
              </Button>
            </Group>
          </Stack>
        </form>
      </Modal>

      <ServerEditModal server={editing} onClose={() => setEditing(null)}
        onSaved={(res) => { if (res.sync_job_id !== undefined) setJobId(res.sync_job_id); }} />
    </Stack>
  );
}
