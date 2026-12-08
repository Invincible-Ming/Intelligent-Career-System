// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createMemoryHistory, createRouter } from "vue-router";

vi.mock("../src/composables/session", () => ({
  session: { options: { registration_enabled: true } },
  login: vi.fn(),
}));
vi.mock("../src/lib/api", async (original) => ({
  ...(await original<typeof import("../src/lib/api")>()),
  api: vi.fn(),
}));

import { login } from "../src/composables/session";
import { api, ApiError } from "../src/lib/api";
import LoginView from "../src/views/LoginView.vue";

async function openLogin() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/login", component: LoginView }],
  });
  await router.push("/login");
  return mount(LoginView, { global: { plugins: [router] } });
}

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

it("checks only valid registration input after a pause and ignores an outdated response", async () => {
  const view = await openLogin();
  vi.useFakeTimers();
  let finishOld!: (result: { available: boolean }) => void;
  vi.mocked(api)
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishOld = resolve;
        }),
    )
    .mockResolvedValueOnce({ available: false })
    .mockResolvedValueOnce({ available: true });
  try {
    const username = view.get("#auth-username");
    await username.setValue("Legacy_User");
    await vi.advanceTimersByTimeAsync(500);
    expect(api).not.toHaveBeenCalled();
    await view.get("button.text-button").trigger("click");
    await username.setValue("ab");
    await vi.advanceTimersByTimeAsync(500);
    expect(api).not.toHaveBeenCalled();
    await username.setValue("Legacy_User");
    await vi.advanceTimersByTimeAsync(449);
    expect(api).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(view.get("[role=status]").text()).toBe("正在检查用户名…");
    const firstSignal = vi.mocked(api).mock.calls[0][3];
    expect(vi.mocked(api).mock.calls[0].slice(0, 3)).toEqual([
      "/auth/username-availability",
      "POST",
      { username: "legacy_user" },
    ]);

    await username.setValue("other_user");
    expect(firstSignal?.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(450);
    finishOld({ available: true });
    await flushPromises();
    expect(view.get("[role=status]").text()).toBe("该用户名已被占用");
    expect(view.get("form button").attributes()).toHaveProperty("disabled");

    await username.setValue("new_user");
    await vi.advanceTimersByTimeAsync(450);
    expect(view.get("[role=status]").text()).toBe("用户名可用");
    expect(view.get("form button").attributes()).not.toHaveProperty("disabled");
  } finally {
    view.unmount();
  }
});

it("allows submission when the lookup is unavailable and reports a final registration conflict", async () => {
  const view = await openLogin();
  vi.useFakeTimers();
  vi.mocked(api)
    .mockRejectedValueOnce(new Error("connection failed"))
    .mockRejectedValueOnce(new ApiError("该用户名不可用", 409));
  try {
    await view.get("button.text-button").trigger("click");
    await view.get("#auth-username").setValue("valid_name");
    await vi.advanceTimersByTimeAsync(450);
    expect(view.get("[role=status]").text()).toContain("提交时会验证用户名");
    expect(view.get("form button").attributes()).not.toHaveProperty("disabled");
    await view.get('input[type="password"]').setValue("synthetic-password");
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(view.get("[role=status]").text()).toBe("该用户名已被占用");
    expect(login).not.toHaveBeenCalled();
  } finally {
    view.unmount();
  }
});
