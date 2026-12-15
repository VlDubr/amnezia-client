import { Alert, Button, Group, NumberInput, PasswordInput, Stack, Switch, Text, Textarea, TextInput } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { ServerInfo } from "../api/types";

export type ServerFieldValues = {
  name: string;
  host: string;
  ssh_port: number | "";
  ssh_user: string;
  ssh_password: string;
  ssh_private_key: string;
  enabled_for_users: boolean;
  client_host: string;
  ssh_jump_host: string;
  ssh_jump_port: number | "";
  ssh_jump_user: string;
  ssh_jump_password: string;
  ssh_jump_key: string;
  jump_removed: boolean;
};

export const EMPTY_SERVER: ServerFieldValues = {
  name: "", host: "", ssh_port: 22, ssh_user: "root", ssh_password: "", ssh_private_key: "", enabled_for_users: true,
  client_host: "", ssh_jump_host: "", ssh_jump_port: 22, ssh_jump_user: "root", ssh_jump_password: "", ssh_jump_key: "",
  jump_removed: false,
};

/** The API never returns secrets, so an edit starts with empty password and key fields. */
export function serverToFields(s: ServerInfo): ServerFieldValues {
  return {
    name: s.name, host: s.host, ssh_port: s.ssh_port, ssh_user: s.ssh_user, ssh_password: "", ssh_private_key: "",
    enabled_for_users: s.enabled_for_users, client_host: s.client_host ?? "",
    ssh_jump_host: s.ssh_jump?.host ?? "", ssh_jump_port: s.ssh_jump?.port ?? 22, ssh_jump_user: s.ssh_jump?.user ?? "root",
    ssh_jump_password: "", ssh_jump_key: "", jump_removed: false,
  };
}

/** Hosts are compared and sent trimmed; the raw input stays in the form so typing is not fought. */
export function normalizeHost(h: string): string {
  return h.trim();
}

/** Canonical host identity so DNS case, trailing dot, and IPv6 brackets match backend `normalize_host`. */
function hostIdentity(h: string): string {
  const s = normalizeHost(h);
  const bare = s.startsWith("[") && s.endsWith("]") ? s.slice(1, -1) : s;
  return bare.includes(":") ? bare.toLowerCase() : bare.toLowerCase().replace(/\.+$/, "");
}

export type ServerPatchBody = {
  name?: string;
  host?: string;
  ssh_port?: number;
  ssh_user?: string;
  ssh_password?: string;
  ssh_private_key?: string;
  enabled_for_users?: boolean;
  client_host?: string | null;
  ssh_jump?: { host: string; port: number; user: string; password?: string; private_key?: string } | null;
};

export type ServerPatchPlan = {
  body: ServerPatchBody;
  valid: boolean;
  jumpHostRequiredError: boolean;
  jumpCredsMissing: boolean;
  hostChangesClientAddress: boolean;
  clientHostChanged: boolean;
};

/** The diff between a loaded server and the form: only changed fields are sent, so two admins editing
 * different parameters do not overwrite each other. Blank secrets mean "keep the stored one". */
export function buildServerPatch(initial: ServerInfo, form: ServerFieldValues): ServerPatchPlan {
  const name = form.name.trim();
  const host = normalizeHost(form.host);
  const sshUser = form.ssh_user.trim();
  const clientHost = normalizeHost(form.client_host);
  const jumpHost = normalizeHost(form.ssh_jump_host);
  const prevJump = initial.ssh_jump;

  // Clearing the jump address by hand is nearly always a mistake; removal is an explicit button instead.
  const jumpHostRequiredError = !!prevJump && jumpHost === "" && !form.jump_removed;
  const sameJumpHost = !!prevJump && hostIdentity(jumpHost) === hostIdentity(prevJump.host);
  const jumpCredsMissing = !form.jump_removed && jumpHost !== "" && !sameJumpHost
    && form.ssh_jump_password === "" && form.ssh_jump_key.trim() === "";

  const body: ServerPatchBody = {};
  if (name !== initial.name) body.name = name;
  if (host !== initial.host) body.host = host;
  if (form.ssh_port !== "" && form.ssh_port !== initial.ssh_port) body.ssh_port = form.ssh_port;
  if (sshUser !== initial.ssh_user) body.ssh_user = sshUser;
  // Whitespace inside a password is significant, so it is never trimmed.
  if (form.ssh_password !== "") body.ssh_password = form.ssh_password;
  if (form.ssh_private_key.trim() !== "") body.ssh_private_key = form.ssh_private_key;
  if (form.enabled_for_users !== initial.enabled_for_users) body.enabled_for_users = form.enabled_for_users;
  if ((clientHost || null) !== (initial.client_host || null)) body.client_host = clientHost || null;

  const jumpPort = form.ssh_jump_port;
  const jumpUser = form.ssh_jump_user.trim();
  const jumpFieldsOk = form.jump_removed || jumpHost === "" || (jumpPort !== "" && jumpUser !== "");

  if (form.jump_removed) {
    if (prevJump) body.ssh_jump = null;
  } else if (jumpHost !== "" && jumpPort !== "" && jumpUser !== "") {
    const touched = !sameJumpHost || jumpHost !== prevJump?.host || jumpPort !== prevJump?.port || jumpUser !== prevJump?.user
      || form.ssh_jump_password !== "" || form.ssh_jump_key.trim() !== "";
    if (touched) {
      const jump: NonNullable<ServerPatchBody["ssh_jump"]> = { host: jumpHost, port: jumpPort, user: jumpUser };
      // Omitted secrets let the backend reuse the stored ones, which it only allows for the same jump host.
      if (form.ssh_jump_password !== "") jump.password = form.ssh_jump_password;
      if (form.ssh_jump_key.trim() !== "") jump.private_key = form.ssh_jump_key;
      body.ssh_jump = jump;
    }
  }

  const valid = name !== "" && host !== "" && sshUser !== "" && form.ssh_port !== ""
    && jumpFieldsOk && !jumpHostRequiredError && !jumpCredsMissing;

  return {
    body, valid, jumpHostRequiredError, jumpCredsMissing,
    hostChangesClientAddress: host !== initial.host && clientHost === "",
    clientHostChanged: clientHost !== (initial.client_host ?? ""),
  };
}

/** The server parameters, shared by the add form and the edit modal. In edit mode the secret fields start
 * empty and stay empty unless the admin types a replacement. */
export function ServerFields({
  mode, initial, value, onChange, jumpHostError, jumpCredsRequired, hostChangesClientAddress, clientHostChanged,
}: {
  mode: "create" | "edit";
  initial?: ServerInfo;
  value: ServerFieldValues;
  onChange: (v: ServerFieldValues) => void;
  jumpHostError?: string;
  jumpCredsRequired?: boolean;
  hostChangesClientAddress?: boolean;
  clientHostChanged?: boolean;
}) {
  const { t } = useTranslation();
  const set = (patch: Partial<ServerFieldValues>) => onChange({ ...value, ...patch });
  const edit = mode === "edit";
  const secretHint = edit ? t("admin.keep_secret_hint") : undefined;
  const jumpHost = normalizeHost(value.ssh_jump_host);

  return (
    <>
      <TextInput label={t("admin.server_name")} value={value.name} required maxLength={128}
        onChange={(e) => set({ name: e.currentTarget.value })} />
      <Group grow align="flex-start">
        <Stack gap={4}>
          <TextInput label={t("admin.host")} value={value.host} required
            onChange={(e) => set({ host: e.currentTarget.value })} />
          {edit && hostChangesClientAddress && (
            <Text size="xs" c="orange">{t("admin.host_affects_clients_hint")}</Text>
          )}
        </Stack>
        {/* A cleared port stays empty so the required check stops the form instead of saving 0 or 22. */}
        <NumberInput label={t("admin.ssh_port")} value={value.ssh_port} min={1} max={65535} allowDecimal={false} required
          onChange={(v) => set({ ssh_port: typeof v === "number" ? v : "" })} />
      </Group>
      <TextInput label={t("admin.ssh_user")} value={value.ssh_user} required
        onChange={(e) => set({ ssh_user: e.currentTarget.value })} />
      <PasswordInput label={t("admin.ssh_password")} value={value.ssh_password} autoComplete="off" description={secretHint}
        onChange={(e) => set({ ssh_password: e.currentTarget.value })} />
      <Textarea label={t("admin.ssh_key")} value={value.ssh_private_key} autosize minRows={2} maxRows={6}
        description={secretHint} styles={{ input: { fontFamily: "monospace", fontSize: 12 } }}
        onChange={(e) => set({ ssh_private_key: e.currentTarget.value })} />
      <Stack gap="xs">
        <Text fw={500} size="sm">{t("admin.relay_section")}</Text>
        <TextInput label={t("admin.client_host")} description={t("admin.client_host_hint")} value={value.client_host}
          onChange={(e) => set({ client_host: e.currentTarget.value })} />
        {edit && clientHostChanged && <Text size="xs" c="dimmed">{t("admin.client_host_reissue_hint")}</Text>}
        <TextInput label={t("admin.ssh_jump_host")} value={value.ssh_jump_host} error={jumpHostError}
          onChange={(e) => set({ ssh_jump_host: e.currentTarget.value })} />
        {value.jump_removed ? (
          <Alert color="orange">
            <Stack gap="xs">
              <Text size="sm">{t("admin.ssh_jump_will_remove")}</Text>
              <Group>
                <Button size="xs" variant="default" onClick={() => set({ jump_removed: false })}>
                  {t("common.cancel")}
                </Button>
              </Group>
            </Stack>
          </Alert>
        ) : (
          <>
            {jumpHost !== "" && (
              <>
                <Group grow>
                  <NumberInput label={t("admin.ssh_jump_port")} value={value.ssh_jump_port} min={1} max={65535}
                    allowDecimal={false} onChange={(v) => set({ ssh_jump_port: typeof v === "number" ? v : "" })} />
                  <TextInput label={t("admin.ssh_jump_user")} value={value.ssh_jump_user}
                    onChange={(e) => set({ ssh_jump_user: e.currentTarget.value })} />
                </Group>
                <PasswordInput label={t("admin.ssh_jump_password")} value={value.ssh_jump_password} autoComplete="off"
                  onChange={(e) => set({ ssh_jump_password: e.currentTarget.value })} />
                <Textarea label={t("admin.ssh_jump_key")} value={value.ssh_jump_key} autosize minRows={2} maxRows={6}
                  styles={{ input: { fontFamily: "monospace", fontSize: 12 } }}
                  onChange={(e) => set({ ssh_jump_key: e.currentTarget.value })} />
              </>
            )}
            {jumpCredsRequired
              ? <Text size="xs" c="orange">{t("admin.ssh_jump_creds_required_hint")}</Text>
              : initial?.ssh_jump && jumpHost !== "" && <Text size="xs" c="dimmed">{t("admin.keep_jump_secret_hint")}</Text>}
            {initial?.ssh_jump && (
              <Group>
                <Button size="xs" variant="subtle" color="red" onClick={() => set({ jump_removed: true })}>
                  {t("admin.ssh_jump_remove")}
                </Button>
              </Group>
            )}
          </>
        )}
      </Stack>
      <Switch label={t("admin.enabled_for_users")} checked={value.enabled_for_users}
        onChange={(e) => set({ enabled_for_users: e.currentTarget.checked })} />
    </>
  );
}
