import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

const read = (path: string) => readFileSync(resolve(__dirname, "..", path), "utf8");
const contact = read("src/components/ContactActions.vue");
const tournament = read("src/pages/common/tournament-detail.vue");
const post = read("src/pages/common/post-detail.vue");

describe("contact actions", () => {
  it("uses icon-only round buttons so rows stay compact", () => {
    expect(contact).toContain('name="message"');
    expect(contact).toContain('name="phone"');
    expect(contact).not.toContain("contact-label");
    expect(contact).toContain("border-radius: 50%");
  });

  it("keeps an accessible name for both icon buttons", () => {
    expect(contact).toContain("向报名用户发送通知");
    expect(contact).toContain('aria-label="拨打电话"');
  });

  it("requires a selected participant to open a conversation", () => {
    expect(contact).toContain('v-if="userId"');
    expect(contact).toContain('target_user_id: props.userId');
  });

  it("sits under the admission badge instead of the action row", () => {
    expect(tournament).toMatch(/registration-side[\s\S]{0,200}?registration-badge[\s\S]{0,220}?<ContactActions/);
    expect(tournament).toMatch(/\.registration-side\{[^}]*flex-direction:column/);
  });

  it("only provides a phone action on the organiser card of a tournament", () => {
    const card = tournament.match(/<ContactActions\s+v-if="!viewerIsOrganizer"[\s\S]*?\/>/)?.[0];
    expect(card).toBeDefined();
    expect(card).not.toContain(":user-id");
    expect(tournament).toContain('t.organizer_phone || (t.club_id ? t.contact_phone : null)');
  });

  it("falls back to the public user id older backends already return", () => {
    // `user_public_id` only exists after the backend deploy; `user_id` is the
    // public id on the currently deployed build, so the chat button keeps
    // working in between.
    expect(tournament).toMatch(/function registrationContactId[\s\S]{0,200}?r\.user_public_id[\s\S]{0,200}?r\.user_id/);
    expect(tournament).toMatch(/typeof current\.organizer_user_id === "string"/);
  });

  it("only provides a phone action on the host card of a post", () => {
    const card = post.match(/<ContactActions[\s\S]*?\/>/)?.[0];
    expect(card).toContain('phone="post.user_phone');
    expect(card).not.toContain(":user-id");
  });
});
