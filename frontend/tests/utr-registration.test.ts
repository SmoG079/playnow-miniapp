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
    utrCommand: vi.fn(), utrRegistration: vi.fn(),
    utrOptions: vi.fn(), localizeUtrOptions: (options: unknown) => options,
    uni: { pageScrollTo: vi.fn() },
  });
  const script = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2020 } }).outputText;
  vm.runInContext(script + '; step.value = "code"; globalThis.page = { code, codeSeconds, step, verify, sendCode, error };', context);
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
