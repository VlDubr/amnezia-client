import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import type { HostKeyInspection, ServerInfo } from "../../api/types";
import { hostIdentity } from "../../components/ServerFields";
import { adminSession, config, err } from "../../../test/fixtures";
import { EMPTY_LOAD } from "../../../test/load";
import { server } from "../../../test/msw";
import { renderApp } from "../../../test/render";

function srv(over: Partial<ServerInfo> = {}): ServerInfo {
  return {
    id: 10, name: "nl-1", host: "203.0.113.10", ssh_port: 22, ssh_user: "root", enabled_for_users: true,
    host_key: "ssh-ed25519 AAAA", client_host: null, ssh_jump: null, connection_revision: "rev-1",
    imported_at: "2026-09-26T00:00:00Z",
    last_ok_at: "2026-09-26T00:00:00Z",
    last_error: null, created_at: "2026-09-26T00:00:00Z", configs_count: 2,
    containers: [{ container: "amnezia-awg2", title: "AmneziaWG", port: "55424" }],
    load: "medium", load_pct: 62, bandwidth_mbps: 1000, expected_clients: null, metrics_iface: null, ...over,
  };
}

function inspection(over: Partial<HostKeyInspection> = {}): HostKeyInspection {
  return {
    target: "server", host: "203.0.113.10", port: 22,
    current_host_key: "ssh-ed25519 AAAA", current_fingerprint: "SHA256:old",
    observed_host_key: "ssh-ed25519 BBBB", observed_fingerprint: "SHA256:new", changed: true,
    connection_revision: "rev-1", ...over,
  };
}

/** Records which hop was inspected and what the acceptance was bound to. */
function hostKeyMocks(data: HostKeyInspection) {
  const targets: string[] = [];
  const accepted: unknown[] = [];
  server.use(
    http.post("/api/admin/servers/10/host-key/inspect", async ({ request }) => {
      targets.push(((await request.json()) as { target: string }).target);
      return HttpResponse.json(data);
    }),
    http.post("/api/admin/servers/10/host-key/accept", async ({ request }) => {
      accepted.push(await request.json());
      return HttpResponse.json(
        { target: data.target, host_key: data.observed_host_key, fingerprint: data.observed_fingerprint, job_id: 8,
          connection_revision: "rev-2" },
        { status: 202 },
      );
    }),
  );
  return { targets, accepted };
}

function jobs(sequence: string[]) {
  let i = 0;
  server.use(
    http.get("/api/jobs/:id", ({ params }) =>
      HttpResponse.json({ id: Number(params.id), kind: "x", status: sequence[Math.min(i++, sequence.length - 1)],
                          attempts: 0, last_error: null })),
  );
}

describe("hostIdentity", () => {
  it("canonicalizes IPv6 shorthand, leading zeros, brackets and case like backend normalize_host", () => {
    expect(hostIdentity("[2001:0db8:0000::1]")).toBe("2001:db8::1");
    expect(hostIdentity("2001:db8::1")).toBe("2001:db8::1");
    expect(hostIdentity("2001:0DB8:0000:0000:0000:0000:0000:0001")).toBe("2001:db8::1");
    expect(hostIdentity("2001:db8:0:1:1:1:1:1")).toBe("2001:db8:0:1:1:1:1:1");  // a single zero group is not compressed
    expect(hostIdentity("2001:db8:0:0:1:0:0:1")).toBe("2001:db8::1:0:0:1");  // longest run, leftmost on ties
    expect(hostIdentity("::")).toBe("::");
    expect(hostIdentity("::1")).toBe("::1");
    expect(hostIdentity("1::")).toBe("1::");
  });

  it("renders IPv4-mapped IPv6 with a dotted tail, matching Python", () => {
    expect(hostIdentity("::ffff:192.0.2.1")).toBe("::ffff:192.0.2.1");
    expect(hostIdentity("::ffff:c000:201")).toBe("::ffff:192.0.2.1");
    expect(hostIdentity("[::FFFF:192.0.2.1]")).toBe("::ffff:192.0.2.1");
    // IPv4-compatible and other embedded tails stay hex, exactly like Python
    expect(hostIdentity("64:ff9b::192.0.2.33")).toBe("64:ff9b::c000:221");
    expect(hostIdentity("::192.0.2.33")).toBe("::c000:221");
  });

  it("lowercases DNS names and strips trailing dots, leaving plain IPv4 untouched", () => {
    expect(hostIdentity("Jump.Example.COM.")).toBe("jump.example.com");
    expect(hostIdentity("203.0.113.10")).toBe("203.0.113.10");
    // a zone id is not parsed as IPv6 here; it falls through to the DNS branch, matching Python for this form
    expect(hostIdentity("fe80::1%eth0")).toBe("fe80::1%eth0");
  });
});

describe("servers", () => {
  it("lists servers with their protocols", async () => {
    adminSession();
    server.use(http.get("/api/admin/servers", () => HttpResponse.json([srv(), srv({ id: 11, name: "de-1", last_error: "timeout" })])));
    renderApp("/admin/servers");
    const row = (await screen.findByText("nl-1")).closest("tr")!;
    expect(within(row).getByText("AmneziaWG")).toBeInTheDocument();
    expect(within(row).getByText("Средняя нагрузка")).toBeInTheDocument();
    expect(screen.getByText("timeout")).toBeInTheDocument();
  });

  it("adds a server and follows the import job", async () => {
    adminSession();
    let body: unknown = null;
    server.use(
      http.get("/api/admin/servers", () => HttpResponse.json([])),
      http.post("/api/admin/servers", async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({ server: srv(), job_id: 5 }, { status: 202 });
      }),
    );
    jobs(["running", "done"]);
    renderApp("/admin/servers");
    await userEvent.click(await screen.findByRole("button", { name: "Добавить сервер" }));
    await userEvent.type(await screen.findByLabelText(/Название/), "nl-1");
    await userEvent.type(screen.getByLabelText(/Адрес сервера/), "203.0.113.10");
    await userEvent.clear(screen.getByLabelText(/SSH-пользователь/));  // prefilled with "root"
    await userEvent.type(screen.getByLabelText(/SSH-пользователь/), "root");
    await userEvent.type(screen.getByLabelText(/SSH-пароль/), "pw");
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Добавить сервер" }));
    expect(await screen.findByText("Готово", {}, { timeout: 4000 })).toBeInTheDocument();
    expect(body).toMatchObject({ name: "nl-1", host: "203.0.113.10", ssh_port: 22, ssh_user: "root", ssh_password: "pw" });
  });

  it("sends client_host and ssh_jump when set", async () => {
    adminSession();
    let body: unknown = null;
    server.use(
      http.get("/api/admin/servers", () => HttpResponse.json([])),
      http.post("/api/admin/servers", async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({ server: srv(), job_id: 5 }, { status: 202 });
      }),
    );
    jobs(["done"]);
    renderApp("/admin/servers");
    await userEvent.click(await screen.findByRole("button", { name: "Добавить сервер" }));
    await userEvent.type(await screen.findByLabelText(/Название/), "de-1");
    await userEvent.type(screen.getByLabelText(/Адрес сервера/), "31.76.54.100");
    await userEvent.type(screen.getByLabelText(/SSH-пароль/), "pw");
    await userEvent.type(screen.getByLabelText(/Адрес для клиентов/), "89.37.193.163");
    await userEvent.type(screen.getByLabelText(/Jump: адрес/), "194.87.216.254");
    await userEvent.type(screen.getByLabelText(/Jump: пароль/), "jpw");
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Добавить сервер" }));
    expect(await screen.findByText("Готово", {}, { timeout: 4000 })).toBeInTheDocument();
    expect(body).toMatchObject({
      client_host: "89.37.193.163",
      ssh_jump: { host: "194.87.216.254", port: 22, user: "root", password: "jpw", private_key: null },
    });
  });

  it("sends null client_host and ssh_jump when left empty", async () => {
    adminSession();
    let body: unknown = null;
    server.use(
      http.get("/api/admin/servers", () => HttpResponse.json([])),
      http.post("/api/admin/servers", async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({ server: srv(), job_id: 5 }, { status: 202 });
      }),
    );
    jobs(["done"]);
    renderApp("/admin/servers");
    await userEvent.click(await screen.findByRole("button", { name: "Добавить сервер" }));
    await userEvent.type(await screen.findByLabelText(/Название/), "nl-1");
    await userEvent.type(screen.getByLabelText(/Адрес сервера/), "h");
    await userEvent.type(screen.getByLabelText(/SSH-пароль/), "pw");
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Добавить сервер" }));
    expect(await screen.findByText("Готово", {}, { timeout: 4000 })).toBeInTheDocument();
    expect(body).toMatchObject({ client_host: null, ssh_jump: null });
  });

  it("shows a connection error when adding", async () => {
    adminSession();
    server.use(
      http.get("/api/admin/servers", () => HttpResponse.json([])),
      http.post("/api/admin/servers", () => err(502, "server_unreachable")),
    );
    renderApp("/admin/servers");
    await userEvent.click(await screen.findByRole("button", { name: "Добавить сервер" }));
    await userEvent.type(await screen.findByLabelText(/Название/), "x");
    await userEvent.type(screen.getByLabelText(/Адрес сервера/), "h");
    await userEvent.clear(screen.getByLabelText(/SSH-пользователь/));  // prefilled with "root"
    await userEvent.type(screen.getByLabelText(/SSH-пользователь/), "root");
    await userEvent.type(screen.getByLabelText(/SSH-пароль/), "pw");
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Добавить сервер" }));
    expect(await screen.findByText("Не удалось подключиться к серверу")).toBeInTheDocument();
  });

  it("edits a server from its row and follows the queued sync job", async () => {
    adminSession();
    let body: unknown = null;
    server.use(
      http.get("/api/admin/servers", () => HttpResponse.json([srv()])),
      http.patch("/api/admin/servers/10", async ({ request }) => {
        body = await request.json();
        // only a connection change makes the backend queue a reconcile job
        return HttpResponse.json({ ...srv({ ssh_port: 2222 }), sync_job_id: 12 });
      }),
    );
    jobs(["running", "done"]);
    renderApp("/admin/servers");
    expect(await screen.findByText("Действия")).toBeInTheDocument();
    const row = (await screen.findByText("nl-1")).closest("tr")!;
    await userEvent.click(within(row).getByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText(/Название/)).toHaveValue("nl-1");
    expect(within(dialog).getByLabelText(/Адрес сервера/)).toHaveValue("203.0.113.10");
    expect(within(dialog).getByLabelText(/SSH-пароль/)).toHaveValue("");
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeDisabled();
    const port = within(dialog).getByLabelText(/SSH-порт/);
    await userEvent.clear(port);
    await userEvent.type(port, "2222");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(body).toEqual({ ssh_port: 2222, expected_revision: "rev-1" }));
    expect(await screen.findByText("Готово", {}, { timeout: 4000 })).toBeInTheDocument();
  });

  it("blocks adding a jump host without credentials", async () => {
    adminSession();
    server.use(http.get("/api/admin/servers", () => HttpResponse.json([])));
    renderApp("/admin/servers");
    await userEvent.click(await screen.findByRole("button", { name: "Добавить сервер" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText(/Название/), "de-1");
    await userEvent.type(within(dialog).getByLabelText(/Адрес сервера/), "31.76.54.100");
    await userEvent.type(within(dialog).getByLabelText(/Jump: адрес/), "194.87.216.254");
    expect(within(dialog).getByText(/Jump-хост новый или его адрес изменился/)).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Добавить сервер" })).toBeDisabled();
    await userEvent.type(within(dialog).getByLabelText(/Jump: пароль/), "jpw");
    expect(within(dialog).getByRole("button", { name: "Добавить сервер" })).toBeEnabled();
  });

  it("clears the typed password when the add modal is canceled", async () => {
    adminSession();
    server.use(http.get("/api/admin/servers", () => HttpResponse.json([])));
    renderApp("/admin/servers");
    await userEvent.click(await screen.findByRole("button", { name: "Добавить сервер" }));
    let dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText(/SSH-пароль/), "topsecret");
    expect(within(dialog).getByLabelText(/SSH-пароль/)).toHaveValue("topsecret");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: "Добавить сервер" }));
    dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText(/SSH-пароль/)).toHaveValue("");
  });
});

describe("server page", () => {
  function page(s: ServerInfo) {
    adminSession();
    server.use(
      http.get("/api/admin/servers/10", () => HttpResponse.json(s)),
      http.get("/api/admin/servers", () => HttpResponse.json([s])),
      http.get("/api/admin/servers/installable", () =>
        HttpResponse.json([{ container: "amnezia-awg2", title: "AmneziaWG" }, { container: "amnezia-xray", title: "XRay" }])),
    );
  }

  it("shows the load section with hardware, recommendations and a capacity form", async () => {
    page(srv());
    let patched: unknown = null;
    server.use(
      http.get("/api/admin/servers/10/load", () => HttpResponse.json({
        ...EMPTY_LOAD,
        specs: { cpu_model: "AMD EPYC 7B13", cores: 2, mem_bytes: 2147483648, disk_bytes: 42949672960, os: "Ubuntu 24.04",
                 kernel: "6.8", iface: "eth0", link_mbps: 1000, uptime_s: 90000 },
        level: "medium", utilisation: 62,
        current: { ts: "2026-09-28T11:59:00Z", cpu: 62, mem: 40, disk: 30, load1: 0.5, rx: 120, tx: 80, clients: 7, iface: "eth0" },
        capacity: { bandwidth_mbps: 1000, expected_clients: 50, metrics_iface: null },
        hints: { link_mbps: 1000, peak_mbps_7d: 640 },
        series: [{ ts: "2026-09-28T11:58:00Z", cpu: 60, mem: 40, rx: 100, tx: 80, clients: 7 },
                 { ts: "2026-09-28T11:59:00Z", cpu: null, mem: null, rx: null, tx: null, clients: null }],
        recommendations: [{ code: "cpu_high", severity: "warning", params: { p95: 86 } },
                          { code: "disk_full", severity: "warning", params: { pct: 91 } },
                          { code: "untracked_protocols", severity: "info", params: { protocols: ["IKEv2"] } }],
        untracked_protocols: ["IKEv2"],
      })),
      http.patch("/api/admin/servers/10", async ({ request }) => {
        patched = await request.json();
        return HttpResponse.json(srv());
      }),
    );
    renderApp("/admin/servers/10");
    expect(await screen.findByText(/AMD EPYC 7B13/)).toBeInTheDocument();
    expect(screen.getByText(/Диск заполнен на 91%/)).toBeInTheDocument();
    // p95 means the busiest 5% of the day, not "most of the day"
    expect(screen.getByText(/В самые загруженные 5% суток CPU выше 80%/)).toBeInTheDocument();
    expect(screen.getByText(/Активность клиентов IKEv2 не учитывается/)).toBeInTheDocument();
    expect(screen.getByText(/Пик за 7 дней: 640 Мбит\/с/)).toBeInTheDocument();
    const clients = screen.getByLabelText(/Расчётное число активных конфигов/);
    await userEvent.clear(clients);
    await userEvent.click(screen.getByRole("button", { name: "Сохранить ёмкость" }));
    await waitFor(() => expect(patched).toEqual({ bandwidth_mbps: 1000, expected_clients: null, metrics_iface: null }));
  });

  it("syncs and toggles availability", async () => {
    page(srv());
    let patched: unknown = null;
    server.use(
      http.post("/api/admin/servers/10/sync", () => HttpResponse.json({ job_id: 7 }, { status: 202 })),
      http.patch("/api/admin/servers/10", async ({ request }) => {
        patched = await request.json();
        return HttpResponse.json(srv({ enabled_for_users: false }));
      }),
    );
    jobs(["done"]);
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Синхронизировать" }));
    expect(await screen.findByText("Готово", {}, { timeout: 4000 })).toBeInTheDocument();
    await userEvent.click(screen.getByLabelText("Доступен пользователям"));
    await waitFor(() => expect(patched).toEqual({ enabled_for_users: false }));
  });

  it("offers to accept a changed host key", async () => {
    page(srv({ last_error: "host_key_mismatch: host key of h changed" }));
    const { targets, accepted } = hostKeyMocks(inspection());
    jobs(["done"]);
    renderApp("/admin/servers/10");
    expect(await screen.findByText(/Ключ хоста сервера изменился/)).toBeInTheDocument();
    expect(screen.getByText("host_key_mismatch: host key of h changed")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Принять новый ключ" }));
    // The alert only opens the review: the fingerprints are compared before anything is pinned.
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/Запомненный отпечаток: SHA256:old/)).toBeInTheDocument();
    expect(within(dialog).getByText(/Отпечаток сейчас: SHA256:new/)).toBeInTheDocument();
    expect(within(dialog).getByText("203.0.113.10:22")).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Принять новый ключ" }));
    await waitFor(() => expect(accepted).toEqual([{
      target: "server", expected_host: "203.0.113.10", expected_port: 22, expected_fingerprint: "SHA256:new",
      expected_revision: "rev-1",
    }]));
    expect(targets).toEqual(["server"]);
    expect(await screen.findByText("Готово", {}, { timeout: 4000 })).toBeInTheDocument();
  });

  it("asks before reinstalling an existing protocol", async () => {
    page(srv());
    const bodies: unknown[] = [];
    server.use(
      http.post("/api/admin/servers/10/containers", async ({ request }) => {
        const body = (await request.json()) as { force?: boolean };
        bodies.push(body);
        return body.force ? HttpResponse.json({ job_id: 9 }, { status: 202 }) : err(409, "already_installed");
      }),
    );
    jobs(["done"]);
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Установить протокол" }));
    expect(await screen.findByRole("button", { name: "XRay" })).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: "AmneziaWG" }));
    await userEvent.click(await screen.findByRole("button", { name: "Да" }));
    await waitFor(() => expect(bodies).toEqual([
      { container: "amnezia-awg2" },
      { container: "amnezia-awg2", force: true },
    ]));
  });

  it("shows xray render options and saves only the overrides", async () => {
    page(srv({ containers: [{ container: "amnezia-xray", title: "XRay", port: "443" }] }));
    const effective = { mobile_fingerprint: "firefox", fragment: { length: "100-200", interval: "10-20" },
                        mihomo_fingerprint: "chrome", spider_x: "" };
    let patched: unknown = null;
    server.use(
      http.get("/api/admin/servers/10/containers/amnezia-xray/render-options", () =>
        HttpResponse.json({ container: "amnezia-xray", options: {}, effective })),
      http.patch("/api/admin/servers/10/containers/amnezia-xray/render-options", async ({ request }) => {
        patched = await request.json();
        return HttpResponse.json({ container: "amnezia-xray", options: patched,
                                   effective: { ...effective, mobile_fingerprint: "ios",
                                                fragment: { length: "50-100", interval: "10-20" } } });
      }),
    );
    renderApp("/admin/servers/10");
    expect(await screen.findByRole("button", { name: "Сохранить" })).toBeDisabled();  // nothing changed yet
    // jsdom keeps the Mantine dropdown display:none, so pick the option with the keyboard, not a click.
    await userEvent.click(await screen.findByRole("combobox", { name: "Fingerprint мобильного профиля" }));
    await userEvent.keyboard("{ArrowDown}{ArrowDown}{Enter}");  // firefox → safari → ios
    const length = screen.getByLabelText(/Длина фрагмента/);
    await userEvent.clear(length);
    await userEvent.type(length, "50-100");
    await userEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(await screen.findByText(/Сохранено\. Перевыдайте конфиги/)).toBeInTheDocument();
    // only the changed fields are sent; a changed field back at its default would be sent as null
    expect(patched).toEqual({ mobile_fingerprint: "ios", fragment: { length: "50-100" } });
  });

  it("does not overwrite another admin's untouched overrides", async () => {
    page(srv({ containers: [{ container: "amnezia-xray", title: "XRay", port: "443" }] }));
    let patched: unknown = null;
    server.use(
      http.get("/api/admin/servers/10/containers/amnezia-xray/render-options", () =>
        HttpResponse.json({ container: "amnezia-xray", options: { spider_x: "/blog", mihomo_fingerprint: "firefox" },
                            effective: { mobile_fingerprint: "firefox", fragment: { length: "100-200", interval: "10-20" },
                                         mihomo_fingerprint: "firefox", spider_x: "/blog" } })),
      http.patch("/api/admin/servers/10/containers/amnezia-xray/render-options", async ({ request }) => {
        patched = await request.json();
        return HttpResponse.json({ container: "amnezia-xray", options: patched,
                                   effective: { mobile_fingerprint: "ios", fragment: { length: "100-200", interval: "10-20" },
                                                mihomo_fingerprint: "firefox", spider_x: "/blog" } });
      }),
    );
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("combobox", { name: "Fingerprint мобильного профиля" }));
    await userEvent.keyboard("{ArrowDown}{ArrowDown}{Enter}");  // firefox → safari → ios
    await userEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(patched).toEqual({ mobile_fingerprint: "ios" }));
  });

  it("blocks saving an overlong spider path", async () => {
    page(srv({ containers: [{ container: "amnezia-xray", title: "XRay", port: "443" }] }));
    server.use(
      http.get("/api/admin/servers/10/containers/amnezia-xray/render-options", () =>
        HttpResponse.json({ container: "amnezia-xray", options: {},
                            effective: { mobile_fingerprint: "firefox", fragment: { length: "100-200", interval: "10-20" },
                                         mihomo_fingerprint: "chrome", spider_x: "" } })),
    );
    renderApp("/admin/servers/10");
    const spider = await screen.findByLabelText(/Spider-путь/);
    await userEvent.type(spider, "/" + "a".repeat(256));
    expect(screen.getByRole("button", { name: "Сохранить" })).toBeDisabled();
  });

  it("resets xray options to the defaults", async () => {
    page(srv({ containers: [{ container: "amnezia-xray", title: "XRay", port: "443" }] }));
    let patched: unknown = null;
    server.use(
      http.get("/api/admin/servers/10/containers/amnezia-xray/render-options", () =>
        HttpResponse.json({ container: "amnezia-xray", options: { mobile_fingerprint: "ios" },
                            effective: { mobile_fingerprint: "ios", fragment: { length: "50-100", interval: "10-20" },
                                         mihomo_fingerprint: "chrome", spider_x: "" } })),
      http.patch("/api/admin/servers/10/containers/amnezia-xray/render-options", async ({ request }) => {
        patched = await request.json();
        return HttpResponse.json({ container: "amnezia-xray", options: {},
                                   effective: { mobile_fingerprint: "firefox",
                                                fragment: { length: "100-200", interval: "10-20" },
                                                mihomo_fingerprint: "chrome", spider_x: "" } });
      }),
    );
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Сбросить к умолчаниям" }));
    await waitFor(() => expect(patched).toEqual({ mobile_fingerprint: null, fragment: { length: null, interval: null },
                                                  mihomo_fingerprint: null, spider_x: null }));
  });

  it("blocks saving an invalid fragment range", async () => {
    page(srv({ containers: [{ container: "amnezia-xray", title: "XRay", port: "443" }] }));
    server.use(
      http.get("/api/admin/servers/10/containers/amnezia-xray/render-options", () =>
        HttpResponse.json({ container: "amnezia-xray", options: {},
                            effective: { mobile_fingerprint: "firefox", fragment: { length: "100-200", interval: "10-20" },
                                         mihomo_fingerprint: "chrome", spider_x: "" } })),
    );
    renderApp("/admin/servers/10");
    const length = await screen.findByLabelText(/Длина фрагмента/);
    await userEvent.clear(length);
    await userEvent.type(length, "200-100");
    expect(screen.getByRole("button", { name: "Сохранить" })).toBeDisabled();
    expect(screen.getAllByText(/Два числа «от-до»/).length).toBeGreaterThan(0);
  });

  it("hides xray options when the container is not installed", async () => {
    page(srv());  // AmneziaWG only
    renderApp("/admin/servers/10");
    await screen.findByText("nl-1");
    expect(screen.queryByText("Настройки Xray-конфигов")).not.toBeInTheDocument();
  });

  it("edits the relay address and jump through PATCH", async () => {
    const jump = { host: "194.87.216.254", port: 22, user: "root" };
    page(srv({ client_host: "89.37.193.163", ssh_jump: jump }));
    const bodies: unknown[] = [];
    server.use(
      http.patch("/api/admin/servers/10", async ({ request }) => {
        bodies.push(await request.json());
        return HttpResponse.json(srv({ client_host: "1.2.3.4", ssh_jump: jump }));
      }),
    );
    renderApp("/admin/servers/10");
    expect(await screen.findByText(/Адрес для клиентов \(relay\): 89.37.193.163/)).toBeInTheDocument();
    expect(screen.getByText(/SSH jump-хост: 194\.87\.216\.254:22 \(root\)/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    const relay = within(dialog).getByLabelText(/Адрес для клиентов/);
    expect(relay).toHaveValue("89.37.193.163");
    await userEvent.clear(relay);
    await userEvent.type(relay, "1.2.3.4");
    expect(within(dialog).getByText(/Новый адрес попадёт только в новые конфиги/)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(bodies[0]).toEqual({ client_host: "1.2.3.4" }));
    await userEvent.click(screen.getAllByRole("button", { name: "Убрать jump" })[0]);
    await userEvent.click(await screen.findByRole("button", { name: "Да" }));
    await waitFor(() => expect(bodies[1]).toEqual({ ssh_jump: null, expected_revision: "rev-1" }));
  });

  it("prefills every parameter and sends only a changed name", async () => {
    page(srv({ client_host: "89.37.193.163", ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    let body: unknown = null;
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      body = await request.json();
      return HttpResponse.json(srv({ name: "nl-2" }));
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText(/Название/)).toHaveValue("nl-1");
    expect(within(dialog).getByLabelText(/Адрес сервера/)).toHaveValue("203.0.113.10");
    expect(within(dialog).getByLabelText(/SSH-порт/)).toHaveValue("22");
    expect(within(dialog).getByLabelText(/SSH-пользователь/)).toHaveValue("root");
    // secrets are never returned by the API, so they start empty and mean "keep the stored one"
    expect(within(dialog).getByLabelText(/SSH-пароль/)).toHaveValue("");
    expect(within(dialog).getByLabelText(/Приватный SSH-ключ/)).toHaveValue("");
    expect(within(dialog).getAllByText(/Пусто — текущий пароль или ключ останется/).length).toBeGreaterThan(0);
    expect(within(dialog).getByLabelText(/Адрес для клиентов/)).toHaveValue("89.37.193.163");
    expect(within(dialog).getByLabelText(/Jump: адрес/)).toHaveValue("194.87.216.254");
    expect(within(dialog).getByLabelText(/Jump: порт/)).toHaveValue("22");
    expect(within(dialog).getByLabelText(/Jump: пользователь/)).toHaveValue("root");
    expect(within(dialog).getByLabelText("Доступен пользователям")).toBeChecked();
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeDisabled();
    const name = within(dialog).getByLabelText(/Название/);
    await userEvent.type(name, "-x");
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeEnabled();
    await userEvent.clear(name);
    await userEvent.type(name, "nl-1");
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeDisabled();  // back at the loaded value
    await userEvent.clear(name);
    await userEvent.type(name, "nl-2");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(body).toEqual({ name: "nl-2" }));
  });

  it("edits host, port, user and secrets, keeping password whitespace", async () => {
    page(srv());
    let body: unknown = null;
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ ...srv({ host: "198.51.100.7", ssh_port: 2222, ssh_user: "admin" }), sync_job_id: 21 });
    }));
    jobs(["running", "done"]);
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    const host = within(dialog).getByLabelText(/Адрес сервера/);
    await userEvent.clear(host);
    await userEvent.type(host, "198.51.100.7");
    // no relay address is set, so the new host would land in freshly issued configs
    expect(within(dialog).getByText(/Адрес для клиентов не задан/)).toBeInTheDocument();
    const relay = within(dialog).getByLabelText(/Адрес для клиентов/);
    await userEvent.type(relay, "89.37.193.163");
    expect(within(dialog).queryByText(/Адрес для клиентов не задан/)).not.toBeInTheDocument();
    await userEvent.clear(relay);
    const port = within(dialog).getByLabelText(/SSH-порт/);
    await userEvent.clear(port);
    await userEvent.type(port, "2222");
    const user = within(dialog).getByLabelText(/SSH-пользователь/);
    await userEvent.clear(user);
    await userEvent.type(user, "admin");
    await userEvent.type(within(dialog).getByLabelText(/SSH-пароль/), "  p w  ");
    const key = "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----";
    await userEvent.type(within(dialog).getByLabelText(/Приватный SSH-ключ/), key);
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(body).toEqual({
      host: "198.51.100.7", ssh_port: 2222, ssh_user: "admin", ssh_password: "  p w  ", ssh_private_key: key,
      expected_revision: "rev-1",
    }));
    expect(await screen.findByText("Готово", {}, { timeout: 4000 })).toBeInTheDocument();
  });

  it("blocks saving while a required field or a port is empty", async () => {
    page(srv());
    const bodies: unknown[] = [];
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      bodies.push(await request.json());
      return HttpResponse.json(srv());
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    const port = within(dialog).getByLabelText(/SSH-порт/);
    await userEvent.clear(port);
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeDisabled();
    await userEvent.type(port, "2200");
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeEnabled();
    await userEvent.clear(within(dialog).getByLabelText(/SSH-пользователь/));
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeDisabled();
    expect(bodies).toEqual([]);
  });

  it("clears the relay address and disables availability from the edit modal", async () => {
    page(srv({ client_host: "89.37.193.163" }));
    let body: unknown = null;
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      body = await request.json();
      return HttpResponse.json(srv({ client_host: null, enabled_for_users: false }));
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.clear(within(dialog).getByLabelText(/Адрес для клиентов/));
    await userEvent.click(within(dialog).getByLabelText("Доступен пользователям"));
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(body).toEqual({ client_host: null, enabled_for_users: false }));
  });

  it("edits the jump port and user without re-entering its credentials", async () => {
    page(srv({ ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    let body: unknown = null;
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      body = await request.json();
      return HttpResponse.json(srv({ ssh_jump: { host: "194.87.216.254", port: 2200, user: "jump" } }));
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText(/Jump: пароль/)).toHaveValue("");
    expect(within(dialog).getByText(/Пусто — текущие пароль или ключ jump-хоста/)).toBeInTheDocument();
    const port = within(dialog).getByLabelText(/Jump: порт/);
    await userEvent.clear(port);
    await userEvent.type(port, "2200");
    const user = within(dialog).getByLabelText(/Jump: пользователь/);
    await userEvent.clear(user);
    await userEvent.type(user, "jump");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    // the stored jump secrets are reused, so they are omitted rather than sent blank
    await waitFor(() => expect(body).toEqual({
      ssh_jump: { host: "194.87.216.254", port: 2200, user: "jump" }, expected_revision: "rev-1",
    }));
  });

  it("requires credentials when the jump address changes", async () => {
    page(srv({ ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    let body: unknown = null;
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      body = await request.json();
      return HttpResponse.json(srv({ ssh_jump: { host: "198.51.100.9", port: 22, user: "root" } }));
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    const host = within(dialog).getByLabelText(/Jump: адрес/);
    await userEvent.clear(host);
    await userEvent.type(host, "198.51.100.9");
    expect(within(dialog).getByText(/Jump-хост новый или его адрес изменился/)).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeDisabled();
    await userEvent.type(within(dialog).getByLabelText(/Jump: пароль/), "jpw");
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeEnabled();
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(body).toEqual({
      ssh_jump: { host: "198.51.100.9", port: 22, user: "root", password: "jpw" }, expected_revision: "rev-1",
    }));
  });

  it("refuses to drop the jump by clearing its address", async () => {
    page(srv({ ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    const bodies: unknown[] = [];
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      bodies.push(await request.json());
      return HttpResponse.json(srv());
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.clear(within(dialog).getByLabelText(/Jump: адрес/));
    expect(within(dialog).getByText(/Укажите адрес jump-хоста или нажмите «Убрать jump»/)).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeDisabled();
    expect(bodies).toEqual([]);  // an accidental clear must never send ssh_jump: null
  });

  it("removes the jump explicitly and can undo that choice", async () => {
    page(srv({ ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    let body: unknown = null;
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ ...srv(), sync_job_id: 30 });
    }));
    jobs(["done"]);
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: "Убрать jump" }));
    expect(within(dialog).getByText(/jump-хост будет удалён/)).toBeInTheDocument();
    expect(within(dialog).queryByLabelText(/Jump: порт/)).not.toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Отмена" }));
    expect(within(dialog).getByLabelText(/Jump: адрес/)).toHaveValue("194.87.216.254");
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeDisabled();
    await userEvent.click(within(dialog).getByRole("button", { name: "Убрать jump" }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(body).toEqual({ ssh_jump: null, expected_revision: "rev-1" }));
    expect(await screen.findByText("Готово", {}, { timeout: 4000 })).toBeInTheDocument();
  });

  it("reopens the edit form from the loaded server without a stale error", async () => {
    page(srv());
    server.use(http.patch("/api/admin/servers/10", () => err(502, "server_unreachable")));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    let dialog = await screen.findByRole("dialog");
    const name = within(dialog).getByLabelText(/Название/);
    await userEvent.clear(name);
    await userEvent.type(name, "draft");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    expect(await within(dialog).findByText(/Не удалось подключиться к серверу/)).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: "Редактировать" }));
    dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText(/Название/)).toHaveValue("nl-1");
    expect(within(dialog).queryByText(/Не удалось подключиться к серверу/)).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeDisabled();
  });

  it("keeps unsaved edits when the server data refreshes underneath", async () => {
    page(srv());
    let body: unknown = null;
    const { queryClient } = renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText(/SSH-пароль/), "  secret  ");
    // another admin's change lands while the form is open: a new object for the same server
    server.use(
      http.get("/api/admin/servers/10", () => HttpResponse.json(srv({ name: "renamed", load_pct: 91 }))),
      http.patch("/api/admin/servers/10", async ({ request }) => {
        body = await request.json();
        return HttpResponse.json(srv({ name: "renamed" }));
      }),
    );
    void queryClient.invalidateQueries({ queryKey: ["admin", "server", 10] });
    expect(await screen.findByRole("heading", { name: "renamed" })).toBeInTheDocument();
    expect(within(dialog).getByLabelText(/SSH-пароль/)).toHaveValue("  secret  ");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    // saving sends only what this admin actually changed, never overwriting the other admin's rename
    await waitFor(() => expect(body).toEqual({ ssh_password: "  secret  ", expected_revision: "rev-1" }));
  });

  it("treats jump address case differences as the same jump host", async () => {
    page(srv({ ssh_jump: { host: "jump.example.com", port: 22, user: "root" } }));
    let body: unknown = null;
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      body = await request.json();
      return HttpResponse.json(srv({ ssh_jump: { host: "Jump.Example.COM", port: 22, user: "root" } }));
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    const host = within(dialog).getByLabelText(/Jump: адрес/);
    await userEvent.clear(host);
    await userEvent.type(host, "Jump.Example.COM");
    expect(within(dialog).queryByText(/Jump-хост новый или его адрес изменился/)).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeEnabled();
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(body).toEqual({
      ssh_jump: { host: "Jump.Example.COM", port: 22, user: "root" }, expected_revision: "rev-1",
    }));
  });

  it("reports a jump rejected by the backend and an unparsable key", async () => {
    page(srv());
    server.use(http.patch("/api/admin/servers/10", () => err(422, "ssh_jump_credentials_required")));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText(/Jump: адрес/), "198.51.100.9");
    await userEvent.type(within(dialog).getByLabelText(/Jump: пароль/), "jpw");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    expect(await within(dialog).findByText(/Для нового jump-хоста укажите пароль или приватный ключ/)).toBeInTheDocument();
    server.use(http.patch("/api/admin/servers/10", () => err(422, "invalid_ssh_key")));
    await userEvent.type(within(dialog).getByLabelText(/Приватный SSH-ключ/), "not a key");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    expect(await within(dialog).findByText(/Не удалось разобрать приватный SSH-ключ/)).toBeInTheDocument();
  });

  it("checks and accepts the server host key without a stored error", async () => {
    page(srv());
    const { targets, accepted } = hostKeyMocks(inspection());
    jobs(["done"]);
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Проверить ключ хоста" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Проверка ключа хоста сервера")).toBeInTheDocument();
    expect(within(dialog).getByText("203.0.113.10:22")).toBeInTheDocument();
    expect(within(dialog).getByText(/Запомненный отпечаток: SHA256:old/)).toBeInTheDocument();
    expect(within(dialog).getByText(/Отпечаток сейчас: SHA256:new/)).toBeInTheDocument();
    expect(within(dialog).getByText(/Ключ хоста сервера отличается от запомненного/)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Принять новый ключ" }));
    await waitFor(() => expect(accepted).toEqual([{
      target: "server", expected_host: "203.0.113.10", expected_port: 22, expected_fingerprint: "SHA256:new",
      expected_revision: "rev-1",
    }]));
    expect(targets).toEqual(["server"]);
    expect(await screen.findByText("Готово", {}, { timeout: 4000 })).toBeInTheDocument();
  });

  it("checks and accepts the jump host key independently", async () => {
    page(srv({ ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    const { targets, accepted } = hostKeyMocks(inspection({
      target: "jump", host: "194.87.216.254", port: 2200,
      current_fingerprint: "SHA256:jump-old", observed_fingerprint: "SHA256:jump-new",
    }));
    jobs(["done"]);
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Проверить ключ jump-хоста" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Проверка ключа jump-хоста")).toBeInTheDocument();
    expect(within(dialog).getByText("194.87.216.254:2200")).toBeInTheDocument();
    expect(within(dialog).getByText(/Запомненный отпечаток: SHA256:jump-old/)).toBeInTheDocument();
    expect(within(dialog).getByText(/Ключ jump-хоста отличается от запомненного/)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Принять новый ключ" }));
    await waitFor(() => expect(accepted).toEqual([{
      target: "jump", expected_host: "194.87.216.254", expected_port: 2200, expected_fingerprint: "SHA256:jump-new",
      expected_revision: "rev-1",
    }]));
    expect(targets).toEqual(["jump"]);
  });

  it("offers the jump check from the host key alert", async () => {
    page(srv({ last_error: "host_key_mismatch: jump key changed", ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    const { targets } = hostKeyMocks(inspection({ target: "jump", host: "194.87.216.254" }));
    renderApp("/admin/servers/10");
    expect(await screen.findByText(/Ключ хоста сервера изменился/)).toBeInTheDocument();
    await userEvent.click(screen.getAllByRole("button", { name: "Проверить ключ jump-хоста" })[0]);
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Проверка ключа jump-хоста")).toBeInTheDocument();
    expect(targets).toEqual(["jump"]);
  });

  it("shows a matching host key with nothing to accept", async () => {
    page(srv());
    hostKeyMocks(inspection({ changed: false, observed_host_key: "ssh-ed25519 AAAA", observed_fingerprint: "SHA256:old" }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Проверить ключ хоста" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/Ключ хоста совпадает с запомненным/)).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Принять новый ключ" })).not.toBeInTheDocument();
  });

  it("offers acceptance for a host key that was never pinned", async () => {
    page(srv({ host_key: null }));
    hostKeyMocks(inspection({ current_host_key: null, current_fingerprint: null, changed: false }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Проверить ключ хоста" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/Запомненный отпечаток: —/)).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Принять новый ключ" })).toBeInTheDocument();
  });

  it("re-inspects the hop on demand", async () => {
    page(srv());
    let calls = 0;
    server.use(http.post("/api/admin/servers/10/host-key/inspect", () => {
      calls += 1;
      return HttpResponse.json(calls === 1
        ? inspection({ changed: false, observed_host_key: "ssh-ed25519 AAAA", observed_fingerprint: "SHA256:old" })
        : inspection());
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Проверить ключ хоста" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/Ключ хоста совпадает с запомненным/)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Обновить" }));
    expect(await within(dialog).findByRole("button", { name: "Принять новый ключ" })).toBeInTheDocument();
    expect(calls).toBe(2);
  });

  it("inspects again every time the review is opened", async () => {
    page(srv());
    let calls = 0;
    server.use(http.post("/api/admin/servers/10/host-key/inspect", () => {
      calls += 1;
      return HttpResponse.json(inspection());
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Проверить ключ хоста" }));
    let dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/Отпечаток сейчас: SHA256:new/)).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: "Проверить ключ хоста" }));
    dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/Отпечаток сейчас: SHA256:new/)).toBeInTheDocument();
    await waitFor(() => expect(calls).toBe(2));  // a cached look could already be stale
  });

  it("reports a jump host key mismatch while inspecting the server", async () => {
    page(srv({ ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    server.use(http.post("/api/admin/servers/10/host-key/inspect", () => err(409, "jump_host_key_mismatch")));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Проверить ключ хоста" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/Ключ jump-хоста изменился/)).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Принять новый ключ" })).not.toBeInTheDocument();
  });

  it("refuses a key that changed again since the inspection", async () => {
    page(srv());
    server.use(
      http.post("/api/admin/servers/10/host-key/inspect", () => HttpResponse.json(inspection())),
      http.post("/api/admin/servers/10/host-key/accept", () => err(409, "host_key_changed_again")),
    );
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Проверить ключ хоста" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Принять новый ключ" }));
    expect(await within(dialog).findByText(/Ключ хоста снова изменился/)).toBeInTheDocument();
    expect(within(dialog).getByText(/Отпечаток сейчас: SHA256:new/)).toBeInTheDocument();
  });

  it("reports a jump removed by another admin while its key was being accepted", async () => {
    page(srv({ ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    server.use(
      http.post("/api/admin/servers/10/host-key/inspect", () => HttpResponse.json(inspection({ target: "jump", host: "194.87.216.254" }))),
      http.post("/api/admin/servers/10/host-key/accept", () => err(422, "no_ssh_jump")),
    );
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Проверить ключ jump-хоста" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Принять новый ключ" }));
    expect(await within(dialog).findByText(/У сервера не задан jump-хост/)).toBeInTheDocument();
  });

  it("carries expected_revision only for connection changes", async () => {
    page(srv());
    const bodies: Record<string, unknown>[] = [];
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      bodies.push((await request.json()) as Record<string, unknown>);
      return HttpResponse.json(srv());
    }));
    renderApp("/admin/servers/10");
    // metadata-only rename must not carry a revision
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    let dialog = await screen.findByRole("dialog");
    const name = within(dialog).getByLabelText(/Название/);
    await userEvent.clear(name);
    await userEvent.type(name, "nl-renamed");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]).toEqual({ name: "nl-renamed" });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    // a connection change must carry the loaded revision
    await userEvent.click(screen.getByRole("button", { name: "Редактировать" }));
    dialog = await screen.findByRole("dialog");
    const port = within(dialog).getByLabelText(/SSH-порт/);
    await userEvent.clear(port);
    await userEvent.type(port, "2222");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(bodies).toHaveLength(2));
    expect(bodies[1]).toEqual({ ssh_port: 2222, expected_revision: "rev-1" });
  });

  it("shows a localized error when the server was modified elsewhere", async () => {
    page(srv());
    server.use(http.patch("/api/admin/servers/10", () => err(409, "server_modified")));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    const port = within(dialog).getByLabelText(/SSH-порт/);
    await userEvent.clear(port);
    await userEvent.type(port, "2222");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    expect(await within(dialog).findByText(/Настройки сервера изменились другим действием/)).toBeInTheDocument();
  });

  it("shows a localized error when the server is busy", async () => {
    page(srv());
    server.use(http.patch("/api/admin/servers/10", () => err(409, "server_busy")));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    const port = within(dialog).getByLabelText(/SSH-порт/);
    await userEvent.clear(port);
    await userEvent.type(port, "2222");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    expect(await within(dialog).findByText(/Сервер сейчас занят другой операцией/)).toBeInTheDocument();
  });

  it("shows a localized error when the revision is missing", async () => {
    page(srv());
    server.use(http.patch("/api/admin/servers/10", () => err(422, "revision_required")));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    const port = within(dialog).getByLabelText(/SSH-порт/);
    await userEvent.clear(port);
    await userEvent.type(port, "2222");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    expect(await within(dialog).findByText(/Не передана ревизия настроек сервера/)).toBeInTheDocument();
  });

  it("clears entered secrets when the edit modal is canceled", async () => {
    page(srv({ ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    let dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText(/SSH-пароль/), "topsecret");
    await userEvent.type(within(dialog).getByLabelText(/Jump: пароль/), "jumppw");
    expect(within(dialog).getByLabelText(/SSH-пароль/)).toHaveValue("topsecret");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: "Редактировать" }));
    dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText(/SSH-пароль/)).toHaveValue("");
    expect(within(dialog).getByLabelText(/Jump: пароль/)).toHaveValue("");
  });

  it("clears typed jump credentials when the jump address changes", async () => {
    page(srv({ ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText(/Jump: пароль/), "jumppw");
    expect(within(dialog).getByLabelText(/Jump: пароль/)).toHaveValue("jumppw");
    const host = within(dialog).getByLabelText(/Jump: адрес/);
    await userEvent.clear(host);
    await userEvent.type(host, "198.51.100.9");
    expect(within(dialog).getByLabelText(/Jump: пароль/)).toHaveValue("");
  });

  it("treats equivalent IPv6 jump forms as the same host, no credentials needed", async () => {
    page(srv({ ssh_jump: { host: "2001:db8::1", port: 22, user: "root" } }));
    let body: unknown = null;
    server.use(http.patch("/api/admin/servers/10", async ({ request }) => {
      body = await request.json();
      return HttpResponse.json(srv({ ssh_jump: { host: "[2001:0db8:0000::1]", port: 22, user: "root" } }));
    }));
    renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Редактировать" }));
    const dialog = await screen.findByRole("dialog");
    const host = within(dialog).getByLabelText(/Jump: адрес/);
    await userEvent.clear(host);
    await userEvent.type(host, "[[2001:0db8:0000::1]");  // `[[` types a literal `[`
    // same host identity → no credential prompt, the stored jump secrets are reused
    expect(within(dialog).queryByText(/Jump-хост новый или его адрес изменился/)).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Сохранить" })).toBeEnabled();
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(body).toEqual({
      ssh_jump: { host: "[2001:0db8:0000::1]", port: 22, user: "root" }, expected_revision: "rev-1",
    }));
  });

  it("removes the server from the panel", async () => {
    page(srv());
    let deleted = false;
    server.use(http.delete("/api/admin/servers/10", () => {
      deleted = true;
      return new HttpResponse(null, { status: 204 });
    }));
    const { router } = renderApp("/admin/servers/10");
    await userEvent.click(await screen.findByRole("button", { name: "Удалить" }));
    await userEvent.click(await screen.findByRole("button", { name: "Да" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/admin/servers"));
    expect(deleted).toBe(true);
  });
});

describe("orphans", () => {
  it("assigns an orphan to a user and reports the limit", async () => {
    adminSession();
    const orphan = config({ id: 3, user_id: null, name: "Old phone", can_render: false });
    let attempt = 0;
    server.use(
      http.get("/api/admin/configs", () => HttpResponse.json([orphan])),
      http.get("/api/admin/users", () => HttpResponse.json([{ id: 1, display_name: "Anna", login: "anna" }])),
      http.post("/api/admin/configs/3/assign", async ({ request }) => {
        attempt += 1;
        expect(await request.json()).toEqual({ user_id: 1 });
        return attempt === 1 ? err(409, "config_limit") : HttpResponse.json({ ...orphan, user_id: 1 });
      }),
    );
    renderApp("/admin/orphans");
    const row = (await screen.findByText("Old phone")).closest("tr")!;
    await userEvent.click(within(row).getByRole("button", { name: "Привязать к пользователю" }));
    await userEvent.click(await screen.findByRole("button", { name: /Anna/ }));
    expect(await screen.findByText("Достигнут лимит конфигов")).toBeInTheDocument();
  });
});

describe("audit", () => {
  it("lists entries and loads more", async () => {
    adminSession();
    const urls: string[] = [];
    server.use(
      http.get("/api/admin/audit", ({ request }) => {
        const url = new URL(request.url);
        urls.push(url.search);
        const before = url.searchParams.get("before");
        const entries = before
          ? [{ id: 1, actor: "admin:1", action: "user_create", target: "user:1", details: {}, ts: "2026-09-26T10:00:00Z" }]
          : Array.from({ length: 100 }, (_, i) => ({ id: 200 - i, actor: "admin:1", action: "user_block", target: "user:2", details: {}, ts: "2026-09-26T11:00:00Z" }));
        return HttpResponse.json(entries);
      }),
    );
    renderApp("/admin/audit");
    expect((await screen.findAllByText("user_block")).length).toBe(100);
    await userEvent.click(screen.getByRole("button", { name: "Показать ещё" }));
    expect(await screen.findByText("user_create")).toBeInTheDocument();
    expect(urls.at(-1)).toContain("before=101");
  });
});
