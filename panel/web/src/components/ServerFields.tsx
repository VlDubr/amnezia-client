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

/** A dotted-quad IPv4 tail as two 16-bit groups, or null when it is not a valid IPv4 address.
 * Leading zeros are rejected, matching Python's `ipaddress`. */
function ipv4Groups(s: string): [number, number] | null {
  const octets = s.split(".");
  if (octets.length !== 4) return null;
  const nums: number[] = [];
  for (const o of octets) {
    if (!/^\d{1,3}$/.test(o) || (o.length > 1 && o[0] === "0")) return null;
    const n = Number(o);
    if (n > 255) return null;
    nums.push(n);
  }
  return [(nums[0] << 8) | nums[1], (nums[2] << 8) | nums[3]];
}

/** Expands one side of an IPv6 address into 16-bit groups. An embedded IPv4 tail is only valid at the very
 * end of the whole address, so it is accepted only when `isTail` and it is the last piece. */
function ipv6Side(side: string, isTail: boolean): number[] | null {
  if (side === "") return [];
  const pieces = side.split(":");
  const groups: number[] = [];
  for (let i = 0; i < pieces.length; i++) {
    const piece = pieces[i];
    if (piece.includes(".")) {
      if (!isTail || i !== pieces.length - 1) return null;
      const v4 = ipv4Groups(piece);
      if (v4 === null) return null;
      groups.push(v4[0], v4[1]);
    } else {
      if (!/^[0-9a-fA-F]{1,4}$/.test(piece)) return null;
      groups.push(parseInt(piece, 16));
    }
  }
  return groups;
}

/** Canonical IPv6 text identical to Python `str(ipaddress.ip_address(...))`: lowercase, no leading zeros,
 * the longest zero run compressed (leftmost on ties), and an IPv4-mapped address rendered with a dotted
 * tail. Returns null when the string is not a valid IPv6 address. */
function canonicalIpv6(bare: string): string | null {
  if (!bare.includes(":") || bare.includes("%")) return null;
  const halves = bare.split("::");
  if (halves.length > 2) return null;
  let groups: number[];
  if (halves.length === 2) {
    const left = ipv6Side(halves[0], false);
    const right = ipv6Side(halves[1], true);
    if (left === null || right === null) return null;
    const missing = 8 - (left.length + right.length);
    if (missing < 1) return null;
    groups = [...left, ...new Array<number>(missing).fill(0), ...right];
  } else {
    const g = ipv6Side(bare, true);
    if (g === null || g.length !== 8) return null;
    groups = g;
  }
  if (groups[0] === 0 && groups[1] === 0 && groups[2] === 0 && groups[3] === 0 && groups[4] === 0 && groups[5] === 0xffff) {
    const a = groups[6];
    const b = groups[7];
    return `::ffff:${a >> 8}.${a & 255}.${b >> 8}.${b & 255}`;
  }
  const hextets = groups.map((g) => g.toString(16));
  let bestStart = -1;
  let bestLen = 0;
  let curStart = -1;
  let curLen = 0;
  for (let i = 0; i < hextets.length; i++) {
    if (hextets[i] === "0") {
      if (curStart === -1) curStart = i;
      curLen += 1;
      if (curLen > bestLen) { bestLen = curLen; bestStart = curStart; }
    } else {
      curStart = -1;
      curLen = 0;
    }
  }
  if (bestLen > 1) {
    return `${hextets.slice(0, bestStart).join(":")}::${hextets.slice(bestStart + bestLen).join(":")}`;
  }
  return hextets.join(":");
}

/** Canonical host identity so DNS case, trailing dot, IPv6 brackets and shorthand match backend `normalize_host`. */
export function hostIdentity(h: string): string {
  const s = normalizeHost(h);
  const bare = s.startsWith("[") && s.endsWith("]") ? s.slice(1, -1) : s;
  return canonicalIpv6(bare) ?? bare.toLowerCase().replace(/\.+$/, "");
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
  /** Required whenever a connection field changes; echoes the loaded ServerInfo.connection_revision. */
  expected_revision?: string;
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

  // A connection change must carry the revision it was diffed against, so the backend can refuse a stale
  // overwrite. Metadata-only edits (name, relay address, availability) do not need it.
  const connectionChanged = body.host !== undefined || body.ssh_port !== undefined || body.ssh_user !== undefined
    || body.ssh_password !== undefined || body.ssh_private_key !== undefined || body.ssh_jump !== undefined;
  if (connectionChanged) body.expected_revision = initial.connection_revision;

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
          onChange={(e) => {
            const host = e.currentTarget.value;
            // Credentials typed for one jump host must never ride along to another: any address edit wipes them.
            set(host === value.ssh_jump_host
              ? { ssh_jump_host: host }
              : { ssh_jump_host: host, ssh_jump_password: "", ssh_jump_key: "" });
          }} />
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
                <Button size="xs" variant="subtle" color="red"
                  onClick={() => set({ jump_removed: true, ssh_jump_password: "", ssh_jump_key: "" })}>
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
