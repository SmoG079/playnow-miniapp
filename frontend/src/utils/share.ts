/** Moments opens a single-page preview without a login session. */
export function isTimelinePreview(): boolean {
  try { return Number(uni.getLaunchOptionsSync?.().scene) === 1154; }
  catch { return false; }
}

export function enableActivitySharing(timeline = true) {
  // #ifdef MP-WEIXIN
  uni.showShareMenu?.({ menus: timeline ? ["shareAppMessage", "shareTimeline"] : ["shareAppMessage"] });
  // #endif
}

export const DEFAULT_ACTIVITY_COVER = "/static/share-app-avatar.jpg";

export function homeShare() {
  return { title: "e球有约 · 网球约球与赛事报名", path: "/pages/home/index", imageUrl: DEFAULT_ACTIVITY_COVER };
}

declare const wx: {
  createOffscreenCanvas?: typeof uni.createOffscreenCanvas;
  canvasToTempFilePath: (options: Omit<UniNamespace.CanvasToTempFilePathOptions, "canvasId">) => void;
  env: { USER_DATA_PATH: string };
};

/** Supply WeChat with a 5:4 image so it does not have to crop the original. */
export function chatShare<T extends { imageUrl: string }>(share: T, fit: "cover" | "contain" = "cover") {
  if (typeof wx === "undefined" || !wx.createOffscreenCanvas) return share;
  const width = 500, height = 400;
  const promise = (async () => {
    const source = /^https:\/\//i.test(share.imageUrl)
      ? await new Promise<string>((resolve, reject) => {
        uni.getImageInfo({ src: share.imageUrl, success: r => resolve(r.path), fail: reject });
      })
      : share.imageUrl;
    const canvas = wx.createOffscreenCanvas!({ type: "2d", width, height }) as
      UniNamespace.OffscreenCanvas & { toDataURL?: (type: string, quality: number) => string };
    const image = canvas.createImage();
    await new Promise<void>((resolve, reject) => {
      image.onload = () => resolve();
      image.onerror = () => reject(new Error("Share image could not be loaded"));
      image.src = source;
    });
    if (!image.width || !image.height) return share;
    const ctx = canvas.getContext("2d");
    const scale = (fit === "cover" ? Math.max : Math.min)(width / image.width, height / image.height);
    const w = image.width * scale, h = image.height * scale;
    ctx.fillStyle = "#f5f7f6";
    ctx.fillRect(0, 0, width, height);
    ctx.drawImage(image, (width - w) / 2, fit === "cover" ? 0 : (height - h) / 2, w, h);

    const data = canvas.toDataURL?.("image/jpeg", 0.9);
    const imageUrl = await new Promise<string>((resolve, reject) => {
      if (data?.startsWith("data:image/jpeg;base64,")) {
        const filePath = `${wx.env.USER_DATA_PATH}/playnow-share-${fit}.jpg`;
        uni.getFileSystemManager().writeFile({
          filePath, data: data.split(",", 2)[1], encoding: "base64",
          success: () => resolve(filePath), fail: reject,
        });
      } else {
        wx.canvasToTempFilePath({ canvas, fileType: "jpg", success: r => resolve(r.tempFilePath), fail: reject });
      }
    });
    return { ...share, imageUrl };
  })().catch(() => share);
  return { ...share, promise };
}

function shareCover(image?: string, fallback = "/static/tennis.jpg") {
  return image && /^https:\/\//i.test(image) && !/^https:\/\/(tmp|usr|localhost|127\.0\.0\.1)([/:]|$)/i.test(image)
    ? image : fallback;
}

export function clubShare(id: number, title?: string, image?: string) {
  const query = `id=${encodeURIComponent(id)}`;
  return { title: title || "网球俱乐部", path: `/pages/common/club-detail?${query}`, query, imageUrl: shareCover(image) };
}

export function guideToMiniProgram() {
  uni.showModal({ title: "进入小程序报名", content: "请点击页面底部的“前往小程序”，进入后登录即可报名。", showCancel: false });
}

export function activityShare(kind: "post" | "tournament", id: string | number, title?: string, image?: string, invite?: string) {
  const query = `id=${encodeURIComponent(id)}${invite ? "&invite=" + encodeURIComponent(invite) : ""}`;
  const imageUrl = shareCover(image, DEFAULT_ACTIVITY_COVER);
  return { title: invite ? `邀请你成为「${title || "网球比赛"}」的搭档` : title || (kind === "post" ? "一起约球" : "网球比赛"),
    path: `/pages/common/${kind === "post" ? "post" : "tournament"}-detail?${query}`, query, imageUrl };
}
