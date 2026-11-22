import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import type { ServerInfo } from "../../api/types";
import { adminSession, config, err } from "../../../test/fixtures";
import { EMPTY_LOAD } from "../../../test/load";
import { server } from "../../../test/msw";
import { renderApp } from "../../../test/render";

function srv(over: Partial<ServerInfo> = {}): ServerInfo {
  return {
    id: 10, name: "nl-1", host: "203.0.113.10", ssh_port: 22, ssh_user: "root", enabled_for_users: true,
    host_key: "ssh-ed25519 AAAA", client_host: null, ssh_jump: null, imported_at: "2026-09-26T00:00:00Z",
    last_ok_at: "2026-09-26T00:00:00Z",
    last_error: null, created_at: "2026-09-26T00:00:00Z", configs_count: 2,
    containers: [{ container: "amnezia-awg2", title: "AmneziaWG", port: "55424" }],
    load: "medium", load_pct: 62, bandwidth_mbps: 1000, expected_clients: null, metrics_iface: null, ...over,
  };
}

function jobs(sequence: string[]) {
  let i = 0;
  server.use(
    http.get("/api/jobs/:id", ({ params }) =>
      HttpResponse.json({ id: Number(params.id), kind: "x", status: sequence[Math.min(i++, sequence.length - 1)],
                          attempts: 0, last_error: null })),
  );
}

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
    let accepted = false;
    server.use(http.post("/api/admin/servers/10/host-key/accept", () => {
      accepted = true;
      return HttpResponse.json({ host_key: "ssh-ed25519 BBBB", job_id: 8 }, { status: 202 });
    }));
    jobs(["done"]);
    renderApp("/admin/servers/10");
    expect(await screen.findByText(/Ключ хоста сервера изменился/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Принять новый ключ" }));
    await userEvent.click(await screen.findByRole("button", { name: "Да" }));
    await waitFor(() => expect(accepted).toBe(true));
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
    page(srv({ client_host: "89.37.193.163", ssh_jump: { host: "194.87.216.254", port: 22, user: "root" } }));
    const bodies: unknown[] = [];
    server.use(
      http.patch("/api/admin/servers/10", async ({ request }) => {
        bodies.push(await request.json());
        return HttpResponse.json(srv({ client_host: "1.2.3.4" }));
      }),
    );
    renderApp("/admin/servers/10");
    expect(await screen.findByText(/Адрес для клиентов \(relay\): 89.37.193.163/)).toBeInTheDocument();
    expect(screen.getByText(/SSH jump-хост: 194\.87\.216\.254:22 \(root\)/)).toBeInTheDocument();
    await userEvent.click(screen.getAllByRole("button", { name: "Адрес для клиентов (relay)" })[0]);
    const dialog = await screen.findByRole("dialog");
    const relay = within(dialog).getByLabelText(/Адрес для клиентов/);
    await userEvent.clear(relay);
    await userEvent.type(relay, "1.2.3.4");
    await userEvent.click(within(dialog).getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(bodies[0]).toEqual({ client_host: "1.2.3.4" }));
    await userEvent.click(screen.getAllByRole("button", { name: "Убрать jump" })[0]);
    await userEvent.click(await screen.findByRole("button", { name: "Да" }));
    await waitFor(() => expect(bodies[1]).toEqual({ ssh_jump: null }));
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
