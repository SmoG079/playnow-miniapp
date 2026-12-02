import fs from "node:fs";
import vm from "node:vm";
import ts from "typescript";
import { expect, it, vi } from "vitest";
import { utrRegistrationPasswordChecks } from "../src/services/utr";

it.each([
  ["Abcdefg1", true],
  ["Abcdefg1!", true],
  ["abcde123", false],
  ["ABCDE123", false],
  ["Abcdefgh", false],
  ["Abcdef1", false],
  ["Abcdefg1\n", false],
  ["A1" + "a".repeat(99), false],
])("checks the UTR website registration requirements for %s", (password, valid) => {
  expect(utrRegistrationPasswordChecks(password).every(rule => rule.met)).toBe(valid);
});

function openVerificationPage() {
  const source = fs.readFileSync(new URL("../src/pages/common/utr-connect.vue", import.meta.url), "utf8")
    .match(/<script setup lang="ts">([\s\S]*?)<\/script>/)![1].replace(/^import[\s\S]*?;\s*/gm, "");
  const context = vm.createContext({
    ref: (value: unknown) => ({ value }), reactive: (value: unknown) => value,
    computed: (get: () => unknown) => ({ get value() { return get(); } }),
    onLoad: vi.fn(), onShow: vi.fn(), onHide: vi.fn(), onUnload: vi.fn(),
    getCurrentInstance: () => null, useSession: vi.fn(),
    utrRegistrationPasswordChecks,
    utrCommand: vi.fn(), utrRegistration: vi.fn(),
    utrOptions: vi.fn(), localizeUtrOptions: (options: unknown) => options,
    setTimeout, clearTimeout,
    uni: { pageScrollTo: vi.fn() },
  });
  const script = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2020 } }).outputText;
  vm.runInContext(script + '; step.value = "code"; globalThis.page = { email, password, accountConsent, code, codeSeconds, step, verify, sendCode, error, submitAccount, needsPlayer };', context);
  return context;
}

it("submits a code after an already-sent reply with no local verification window", async () => {
  const { page, utrCommand, utrRegistration } = openVerificationPage();
  utrCommand.mockResolvedValueOnce({ outcome: "alreadySent", sent: false, code_remaining_seconds: 0, resend_in_seconds: 60 });
  utrCommand.mockResolvedValueOnce({ verified: true });
  utrRegistration.mockResolvedValue({ state: "onboarding" });
  await page.sendCode();
  expect(page.codeSeconds.value).toBe(0);
  page.code.value = "012345";
  await page.verify();
  expect(utrCommand).toHaveBeenLastCalledWith("registration/verify", { code: "012345" });
  expect(utrRegistration).toHaveBeenCalledOnce();
  expect(page.step.value).toBe("profile");
});

it("checks existing progress using the same button when no code is entered", async () => {
  const { page, utrCommand, utrRegistration } = openVerificationPage();
  utrRegistration.mockResolvedValue({ state: "onboarding" });
  await page.verify();
  expect(utrCommand).not.toHaveBeenCalled();
  expect(utrRegistration).toHaveBeenCalledOnce();
  expect(page.step.value).toBe("profile");
});

it("shows a verification failure when UTR rejects the code and the email is still pending", async () => {
  const { page, utrCommand, utrRegistration } = openVerificationPage();
  page.code.value = "123456";
  utrCommand.mockResolvedValue({ verified: false, outcome: "invalid" });
  utrRegistration.mockResolvedValue({ state: "email_verification_required" });
  await page.verify();
  expect(page.step.value).toBe("code");
  expect(page.error.value).toBe("验证失败：验证码有误，请重新输入。");
});

it("resumes an existing account without requesting a fresh code", async () => {
  const { page, utrCommand } = openVerificationPage();
  page.step.value = "signup";
  page.email.value = "example@example.com";
  page.password.value = "Abcdefg1";
  page.accountConsent.value = true;
  utrCommand.mockResolvedValue({ state: "email_verification_required", resumed_existing: true });
  await page.submitAccount();
  expect(utrCommand).toHaveBeenCalledOnce();
  expect(utrCommand).toHaveBeenCalledWith("registration", {
    email: "example@example.com", password: "Abcdefg1", remember_login: true,
  });
  expect(page.step.value).toBe("code");
});

it("keeps registration in the code step so sending can be retried", async () => {
  const { page, utrCommand } = openVerificationPage();
  page.step.value = "signup";
  page.email.value = "example@example.com";
  page.password.value = "Abcdefg1";
  page.accountConsent.value = true;
  utrCommand.mockResolvedValueOnce({ state: "email_verification_required" })
    .mockResolvedValueOnce({ outcome: "verification_wait_timeout" })
    .mockResolvedValueOnce({ sent: true, code_remaining_seconds: 60, resend_in_seconds: 60 });
  await page.submitAccount();
  expect(page.step.value).toBe("code");
  expect(page.error.value).toContain("发送验证码」重试");
  await page.sendCode();
  expect(utrCommand).toHaveBeenLastCalledWith("registration/code");
  expect(page.codeSeconds.value).toBe(60);
});

it("honors a successful response after ten seconds without issuing a second send", async () => {
  vi.useFakeTimers();
  try {
    const { page, utrCommand } = openVerificationPage();
    utrCommand.mockReturnValue(new Promise(resolve => {
      setTimeout(() => resolve({ sent: true, code_remaining_seconds: 60, resend_in_seconds: 60 }), 11000);
    }));
    const waiting = page.sendCode();
    await vi.advanceTimersByTimeAsync(9999);
    expect(page.error.value).toBe("");
    await vi.advanceTimersByTimeAsync(1);
    expect(page.error.value).toBe("");
    await vi.advanceTimersByTimeAsync(1000);
    await waiting;
    expect(page.error.value).toBe("");
    expect(page.codeSeconds.value).toBe(60);
    expect(utrCommand).toHaveBeenCalledOnce();
  } finally {
    vi.useRealTimers();
  }
});

it("guides an already verified account to login, then opens player creation directly", async () => {
  const { page, utrCommand } = openVerificationPage();
  page.step.value = "signup";
  page.email.value = "example@example.com";
  page.password.value = "Abcdefg1";
  page.accountConsent.value = true;
  utrCommand.mockResolvedValueOnce({ state: "existing_account" });
  await page.submitAccount();
  expect(page.step.value).toBe("login");
  expect(page.error.value).toContain("已创建 UTR 账号");
  expect(page.accountConsent.value).toBe(false);

  page.password.value = "Abcdefg1";
  page.accountConsent.value = true;
  utrCommand.mockResolvedValueOnce({ state: "onboarding", next_step: "create-player" });
  await page.submitAccount();
  expect(utrCommand.mock.calls.map(([path]: [string]) => path)).toEqual(["registration", "login"]);
  expect(page.step.value).toBe("profile");
  expect(page.needsPlayer.value).toBe(true);
});

it.each(["signup", "login"])("requires explicit consent before submitting %s", (step) => {
  const { page, utrCommand } = openVerificationPage();
  page.step.value = step;
  page.email.value = "example@example.com";
  page.password.value = "Abcdefg1";
  expect(page.accountConsent.value).toBe(false);
  page.submitAccount();
  expect(utrCommand).not.toHaveBeenCalled();
  expect(page.error.value).toContain("同意 PlayNow 连接");
});
