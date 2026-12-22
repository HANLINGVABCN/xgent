import {svgIcon} from './chat-view.js';

var IMG_EXT = { jpg: 1, jpeg: 1, png: 1, gif: 1, webp: 1, bmp: 1, avif: 1 };
var VIDEO_EXT = { mp4: 1, webm: 1, mov: 1, m4v: 1, mkv: 1 };
var AUDIO_EXT = { mp3: 1, wav: 1, ogg: 1, m4a: 1, flac: 1, aac: 1 };

export function mediaKindFromName(filename) {
  var m = /\.([a-zA-Z0-9]+)$/.exec(String(filename || ""));
  var ext = m ? m[1].toLowerCase() : "";
  if (IMG_EXT[ext]) return "photo";
  if (VIDEO_EXT[ext]) return "video";
  if (AUDIO_EXT[ext]) return "audio";
  return "file";
}

export function createChatMedia(ctx) {
  var api = ctx.api;
  var toast = ctx.toast;
  var copyText = ctx.copyText;
  var isNearBottom = ctx.isNearBottom;
  var scrollDown = ctx.scrollDown;
  var makeBubble = ctx.makeBubble;
  var actionNode = ctx.actionNode;
  var actionButton = ctx.actionButton;
  var actionMessage = ctx.actionMessage;
  var showAction = ctx.showAction;
  var getConversationId = ctx.getConversationId;

  var lightbox = document.getElementById("lightbox");
  var lightboxImg = document.getElementById("lightbox-img");
  var lightboxFilename = document.getElementById("lightbox-filename");
  var lightboxDl = document.getElementById("lightbox-dl");
  var lightboxExt = document.getElementById("lightbox-ext");
  var lightboxZoomLabel = document.getElementById("lightbox-zoom-label");
  var currentRotate = 0, currentZoom = 1, lightboxReturnFocus = null, lightboxModalId = null;

  function applyLightboxTransform() {
    lightboxImg.style.transform = currentRotate || currentZoom !== 1
      ? "rotate(" + currentRotate + "deg) scale(" + currentZoom + ")" : "none";
    lightboxImg.classList.toggle("zoomed", currentZoom > 1.01);
    if (lightboxZoomLabel) lightboxZoomLabel.textContent = Math.round(currentZoom * 100) + "%";
  }

  function setLightboxZoom(next) {
    currentZoom = Math.max(0.5, Math.min(4, Math.round(next * 100) / 100));
    applyLightboxTransform();
  }

  function openLightbox(url, name, displayUrl = url) {
    lightboxReturnFocus = document.activeElement;
    currentRotate = 0; currentZoom = 1;
    applyLightboxTransform();
    lightboxImg.src = displayUrl;
    lightboxFilename.textContent = name || "图片预览";
    lightboxDl.href = url;
    lightboxDl.download = name || "image.png";
    lightboxExt.href = url;
    lightbox.classList.add("open");
    if (!lightboxModalId) {
      lightboxModalId = window.__xgentFullscreenBack?.push(function (viaBack) { closeLightbox(viaBack === true); }) || null;
    }
    document.getElementById("lightbox-close")?.focus({preventScroll: true});
  }

  function previewMedia(url, name, kind) {
    if (!url || !(url.startsWith('blob:') || /^\/api\//.test(url))) return;
    document.getElementById('media-preview-dialog')?.close();
    const dialog = document.createElement('dialog');
    dialog.id = 'media-preview-dialog';
    dialog.setAttribute('aria-label', '媒体预览');
    const header = document.createElement('header');
    const title = document.createElement('strong');
    const close = document.createElement('button');
    title.textContent = name || '媒体预览';
    close.type = 'button';
    close.textContent = '×';
    close.setAttribute('aria-label', '关闭媒体预览');
    close.onclick = () => dialog.close();
    header.append(title, close);
    const area = document.createElement('div');
    area.className = 'media-preview-stage';
    const media = document.createElement(kind === 'video' ? 'video' : kind === 'audio' ? 'audio' : 'img');
    if (kind === 'video' || kind === 'audio') {
      media.controls = true; media.preload = 'none'; media.playsInline = true;
    } else {
      media.alt = name || '图片'; media.decoding = 'async';
    }
    media.src = url;
    area.appendChild(media);
    dialog.append(header, area);
    const hint = document.createElement('div');
    hint.className = 'media-preview-error';
    hint.hidden = true;
    hint.setAttribute('role', 'alert');
    const errorText = document.createElement('span');
    const retry = document.createElement('button');
    const download = document.createElement('a');
    errorText.textContent = (kind === 'photo' ? '图片' : '媒体') + '暂时加载失败，可重试或下载原文件。';
    retry.type = 'button';
    retry.textContent = '重新加载';
    retry.onclick = () => {
      hint.hidden = true;
      if (url.startsWith('blob:')) media.src = url;
      else {
        const next = new URL(url, location.origin);
        next.searchParams.set('preview_retry', Date.now());
        media.src = next.pathname + next.search;
      }
      if (media.play) media.play().catch(() => {});
    };
    download.href = url;
    download.download = name || 'file';
    download.textContent = '下载原文件';
    hint.append(errorText, retry, download);
    area.append(hint);
    media.onerror = () => { hint.hidden = false; };
    media.addEventListener(kind === 'photo' ? 'load' : 'loadeddata', () => { hint.hidden = true; });
    const focused = document.activeElement;
    dialog.addEventListener('close', () => {
      if (media.pause) media.pause();
      media.removeAttribute('src');
      if (media.load) media.load();
      dialog.remove();
      focused?.focus({preventScroll: true});
    }, {once: true});
    dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
    document.body.append(dialog);
    dialog.showModal();
    close.focus();
    if (kind === 'video' || kind === 'audio') media.play().catch(() => {});
  }

  function closeLightbox(fromHistory) {
    if (!lightbox.classList.contains("open")) return;
    var mid = lightboxModalId;
    lightboxModalId = null;
    if (mid) window.__xgentFullscreenBack?.release(mid, fromHistory !== true);
    lightbox.classList.remove("open");
    lightboxImg.src = "";
    currentRotate = 0; currentZoom = 1;
    applyLightboxTransform();
    lightboxReturnFocus?.focus?.({preventScroll: true});
    lightboxReturnFocus = null;
  }

  document.getElementById("lightbox-close").addEventListener("click", closeLightbox);
  document.getElementById("lightbox-rotate").addEventListener("click", function () {
    currentRotate = (currentRotate + 90) % 360;
    applyLightboxTransform();
  });
  document.getElementById("lightbox-zoom-in")?.addEventListener("click", function () { setLightboxZoom(currentZoom + 0.25); });
  document.getElementById("lightbox-zoom-out")?.addEventListener("click", function () { setLightboxZoom(currentZoom - 0.25); });
  lightboxImg.addEventListener("click", function (e) {
    e.stopPropagation();
    setLightboxZoom(currentZoom > 1.05 ? 1 : 2);
  });
  lightbox.addEventListener("wheel", function (e) {
    if (!lightbox.classList.contains("open")) return;
    e.preventDefault();
    setLightboxZoom(currentZoom + (e.deltaY < 0 ? 0.2 : -0.2));
  }, {passive: false});
  document.addEventListener("keydown", function (e) {
    if (!lightbox.classList.contains("open")) return;
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closeLightbox(); }
    else if (e.key === "+" || e.key === "=") { e.preventDefault(); setLightboxZoom(currentZoom + 0.25); }
    else if (e.key === "-") { e.preventDefault(); setLightboxZoom(currentZoom - 0.25); }
    else if (e.key === "0") { e.preventDefault(); setLightboxZoom(1); }
  }, true);
  lightbox.addEventListener("click", function (e) {
    if (e.target === lightbox || e.target.classList.contains("lightbox-img-wrap")) closeLightbox();
  });

  function sizeImagePlaceholder(container, width, height) {
    if (!(Number.isFinite(width) && width > 0 && Number.isFinite(height) && height > 0)) return;
    var scale = Math.min(1, 440 / width, 420 / height);
    container.style.setProperty('--media-photo-width', (width * scale) + 'px');
    container.style.setProperty('--media-photo-ratio', width + ' / ' + height);
  }

  function previewFile(item) {
    const cid = item.conversation_id || getConversationId();
    if (window.XGentWorkbench?.previewFile) {
      window.XGentWorkbench.previewFile({...item, source: {conversation_id: cid, record_id: Number(String(item.id).split(':')[0])}});
      return;
    }
    const box = actionNode('div'), content = actionNode('div');
    const download = actionNode('a', '下载原文件', 'wb-btn');
    download.href = item.download_url;
    download.download = item.filename;
    box.append(download, content);
    showAction(item.filename || '文件预览', box);
    let sequence = 0;
    async function load(offset, back) {
      const version = ++sequence;
      content.replaceChildren(actionMessage('读取文件预览…'));
      try {
        const page = await api('/api/workbench/artifacts/preview?id=' + encodeURIComponent(item.id) + '&offset=' + offset + '&conversation_id=' + encodeURIComponent(cid));
        if (version !== sequence || !box.isConnected) return;
        const pre = actionNode('pre', page.text, 'wb-pre wb-document-preview');
        const prev = actionButton('上一页', () => load(back.at(-1), back.slice(0, -1)));
        const next = actionButton('下一页', () => load(page.next_offset, [...back, offset]));
        prev.disabled = !back.length;
        next.disabled = page.eof;
        content.replaceChildren(prev, next, pre);
      } catch (error) {
        if (version === sequence && box.isConnected) content.replaceChildren(actionMessage(error.message, true));
      }
    }
    load(0, []);
  }

  function updateMediaContent(container, item) {
    container._mediaItem = item;
    let modeBadge = container.querySelector('.media-ingress-badge');
    if (item.ingress_mode) {
      if (!modeBadge) {
        modeBadge = document.createElement('span');
        modeBadge.className = 'media-ingress-badge';
        container.appendChild(modeBadge);
      }
      modeBadge.dataset.mode = item.ingress_mode;
      modeBadge.textContent = item.ingress_mode === 'server_upload' ? '↑ 上传 · 仅路径' : '📎 附件';
      modeBadge.title = item.ingress_mode === 'server_upload'
        ? '保存在服务器，AI 仅收到路径和元数据'
        : '附件按类型交给 AI；两种模式均按 Bot 能力同步 Telegram';
    } else if (modeBadge) {
      modeBadge.remove();
    }
    const body = container.querySelector('.fc-body');
    if (body) {
      let details = body.querySelector('.fc-details');
      if (!details) {
        details = document.createElement('small');
        details.className = 'fc-details';
        body.appendChild(details);
      }
      details.textContent = [
        item.size != null
          ? (item.size / 1024 / 1024 >= 1 ? (item.size / 1024 / 1024).toFixed(1) + ' MiB' : Math.ceil(item.size / 1024) + ' KiB')
          : null,
        item.mime_type
      ].filter(Boolean).join(' · ');
    }
    const card = container.querySelector('.file-card');
    if (card && item.id && item.download_url) {
      let preview = card.querySelector('.fc-preview');
      if (!preview) {
        preview = document.createElement('button');
        preview.type = 'button';
        preview.className = 'fc-preview';
        preview.textContent = '预览';
        card.insertBefore(preview, card.querySelector('.fc-dl'));
      }
      preview.onclick = event => { event.stopPropagation(); previewFile(container._mediaItem); };
      card.onclick = event => { if (!event.target.closest('.fc-dl,.fc-preview')) previewFile(container._mediaItem); };
    }
    if (item.kind === 'photo') sizeImagePlaceholder(container, item.width, item.height);
    container.querySelectorAll('a.media-dl,a.fc-dl').forEach(function (link) {
      link.href = item.download_url;
      link.download = item.filename || 'file';
    });
    var versions = container.querySelector('.media-versions');
    if (item.versions_id && !versions) {
      versions = document.createElement('button');
      versions.type = 'button';
      versions.className = 'media-versions';
      versions.textContent = '版本';
      versions.addEventListener('click', function (e) {
        e.stopPropagation();
        if (window.XGentWorkbench?.attachmentVersions) window.XGentWorkbench.attachmentVersions(container._mediaItem);
        else toast('附件详情模块未加载，请刷新后重试。', true);
      });
      container.appendChild(versions);
    } else if (!item.versions_id && versions) {
      versions.remove();
    }
  }

  function canReuseMediaContent(container, item) {
    var previous = container._mediaItem;
    if (!previous || previous.kind !== item.kind || previous.error !== item.error) return false;
    if (previous.sha256 && item.sha256 && previous.sha256 !== item.sha256) return false;
    // Accepted uploads retain their decoded local preview. Only metadata and
    // download links change; the same image element and blob URL stay visible.
    if (previous.local_preview && previous.filename === item.filename && item.download_url) return true;
    if (previous.path && item.path) return previous.path === item.path;
    return previous.download_url === item.download_url && previous.filename === item.filename;
  }

  function imageSourceUrl(item) {
    var url = item.download_url;
    if (url && url.startsWith('/api/') && item.conversation_id) {
      const scoped = new URL(url, location.origin);
      scoped.searchParams.set('conversation_id', item.conversation_id);
      url = scoped.pathname + scoped.search;
    }
    if (url && !/^(blob:|data:)/.test(url) && /^[0-9a-f]{64}$/.test(item.sha256 || '')) {
      return url + (url.includes('?') ? '&' : '?') + 'image_version=' + item.sha256;
    }
    return url;
  }

  function makeMediaContent(item) {
    var kind = item.kind, filename = item.filename, downloadUrl = item.download_url;
    var container = document.createElement("div");
    container.className = "media-item";
    if (downloadUrl || kind === 'photo') {
      var media = null;
      if (kind === "photo") {
        container.classList.add('media-photo');
        container.dataset.imageState = 'loading';
        sizeImagePlaceholder(container, item.width, item.height);
        var imageFrame = document.createElement('div');
        imageFrame.className = 'media-image-frame';
        imageFrame.setAttribute('aria-busy', 'true');
        var state = document.createElement('span');
        state.className = 'media-load-state';
        state.textContent = '图片加载中…';
        var retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'media-image-retry';
        retry.textContent = '重新加载';
        retry.hidden = true;
        media = document.createElement("img");
        media.loading = "lazy";
        media.decoding = 'async';
        media.className = "media-img";
        media.alt = filename || "图片";
        media.addEventListener("click", function () {
          const source = media.currentSrc || media.src;
          openLightbox(container._mediaItem.download_url || source, container._mediaItem.filename, /^blob:/.test(source) ? source : undefined);
        });
        media.addEventListener('load', function () {
          var source = media.src;
          sizeImagePlaceholder(container, media.naturalWidth, media.naturalHeight);
          var decoded = media.decode ? media.decode().catch(function () {}) : Promise.resolve();
          decoded.then(function () {
            if (media.src !== source || !media.naturalWidth) return;
            container.dataset.imageState = 'ready';
            imageFrame.setAttribute('aria-busy', 'false');
          });
        });
        media.addEventListener("error", function () {
          container.dataset.imageState = 'error';
          imageFrame.setAttribute('aria-busy', 'false');
          state.textContent = '图片加载失败';
          retry.hidden = !container._mediaItem.download_url;
        });
        retry.addEventListener('click', function () {
          container.dataset.imageState = 'loading';
          imageFrame.setAttribute('aria-busy', 'true');
          state.textContent = '图片加载中…';
          retry.hidden = true;
          var url = imageSourceUrl(container._mediaItem);
          media.src = url + (url.startsWith('blob:') ? '' : (url.includes('?') ? '&' : '?') + 'image_retry=' + Date.now());
        });
        imageFrame.append(media, state, retry);
        if (downloadUrl) {
          media.src = imageSourceUrl(item);
        } else {
          container.dataset.imageState = 'error';
          state.textContent = item.error || '图片暂不可下载';
          imageFrame.setAttribute('aria-busy', 'false');
        }
      } else if (kind === "video") {
        media = document.createElement("video");
        media.src = downloadUrl;
        media.controls = true;
        media.preload = "metadata";
        media.className = "media-video";
      } else if (kind === "audio") {
        media = document.createElement("audio");
        media.src = downloadUrl;
        media.controls = true;
        media.preload = "metadata";
        media.className = "media-audio";
      }

      var dlBtn = document.createElement("a");
      dlBtn.className = "media-dl";
      dlBtn.href = downloadUrl;
      dlBtn.download = filename || "file";
      dlBtn.title = "下载文件";
      dlBtn.setAttribute("aria-label", "下载 " + (filename || "文件"));
      dlBtn.innerHTML = svgIcon("down");

      if (kind === 'photo') {
        var stage = document.createElement("div");
        stage.className = "media-stage";
        stage.appendChild(imageFrame);
        if (downloadUrl) stage.appendChild(dlBtn);
        container.appendChild(stage);
      } else if (media) {
        var mediaStage = document.createElement("div");
        mediaStage.className = "media-stage";
        mediaStage.appendChild(media);
        if (downloadUrl) mediaStage.appendChild(dlBtn);
        container.appendChild(mediaStage);
      } else {
        var card = document.createElement("div");
        card.className = "file-card";
        var fcIcon = document.createElement("div");
        fcIcon.className = "fc-icon";
        fcIcon.innerHTML = svgIcon("attach");
        var fcBody = document.createElement("div");
        fcBody.className = "fc-body";
        var fcName = document.createElement("div");
        fcName.className = "fc-name";
        fcName.textContent = filename || "文件";
        fcBody.appendChild(fcName);
        var fcBtn = document.createElement("a");
        fcBtn.className = "fc-dl";
        fcBtn.href = downloadUrl;
        fcBtn.download = filename || "file";
        fcBtn.target = "_blank";
        fcBtn.rel = "noopener noreferrer";
        fcBtn.innerHTML = svgIcon("down") + "<span>下载</span>";
        card.appendChild(fcIcon);
        card.appendChild(fcBody);
        card.appendChild(fcBtn);
        card.addEventListener("click", function (e) {
          if (e.target.closest(".fc-dl")) return;
          fcBtn.click();
        });
        container.appendChild(card);
      }
    } else {
      container.classList.add("media-error");
      container.textContent = (filename || (kind === "photo" ? "图片" : "文件")) +
        "\n" + (item.error || "文件暂不可下载");
    }
    updateMediaContent(container, item);
    return container;
  }

  function setInlineMedia(entry, items) {
    var stick = isNearBottom();
    items = items.map(item => {
      const mime = String(item.mime_type || '').toLowerCase();
      const kind = mime.startsWith('image/') && mime !== 'image/svg+xml' ? 'photo'
        : mime.startsWith('video/') ? 'video'
        : mime.startsWith('audio/') ? 'audio' : item.kind;
      return kind === item.kind ? item : {...item, delivery_kind: item.delivery_kind || item.kind, kind};
    });
    if (!items.length) {
      if (entry.mediaContainer) entry.mediaContainer.remove();
      if (entry.mediaPaths) entry.mediaPaths.remove();
      entry.mediaContainer = entry.mediaPaths = null;
      entry.bubble.classList.remove("has-media");
      return;
    }
    if (!entry.mediaContainer) {
      entry.mediaContainer = document.createElement("div");
      entry.mediaContainer.className = "message-media";
      entry.bubble.insertBefore(entry.mediaContainer, entry.body);
    }
    entry.mediaContainer.classList.toggle('generated-gallery', entry.role !== 'user' && items.length > 1);
    var previousItems = Array.from(entry.mediaContainer.children), retainedItems = new Set();
    var paths = [];
    var displayedText = String(entry.rawText || "").replace(/\\/g, "/");
    items.forEach(function (item, index) {
      var content = previousItems.find(node => !retainedItems.has(node) && canReuseMediaContent(node, item));
      if (content) updateMediaContent(content, item);
      else content = makeMediaContent(item);
      if (entry.role !== 'user' && item.path && item.kind !== 'file') {
        const staleName = content.querySelector('.media-filename');
        if (staleName) staleName.remove();
        let path = content.querySelector('.generated-path');
        if (!path) {
          path = document.createElement('button');
          path.type = 'button';
          path.className = 'generated-path';
          content.appendChild(path);
        }
        path.textContent = item.path;
        path.title = item.path + '（点击复制）';
        path.onclick = () => copyText(item.path).then(() => toast('已复制路径'));
      }
      retainedItems.add(content);
      if (entry.mediaContainer.children[index] !== content) {
        entry.mediaContainer.insertBefore(content, entry.mediaContainer.children[index] || null);
      }
      if (item.path && displayedText.indexOf(item.path.replace(/\\/g, "/")) < 0) paths.push(item.path);
    });
    previousItems.forEach(function (node) { if (!retainedItems.has(node)) node.remove(); });
    entry.bubble.classList.toggle("has-media", items.length > 0);
    if (entry.mediaPaths) entry.mediaPaths.remove();
    entry.mediaPaths = null;
    if (paths.length && entry.role === 'user') {
      entry.mediaPaths = document.createElement("div");
      entry.mediaPaths.className = "media-paths";
      entry.mediaPaths.classList.add('media-paths-compact');
      paths.forEach(function (path) {
        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'media-path-copy';
        button.textContent = '已保存 · ' + path;
        button.title = path + '（点击复制）';
        button.setAttribute('aria-label', '复制服务器路径 ' + path);
        button.addEventListener('click', () => copyText(path).then(() => toast('已复制服务器路径')).catch(() => toast('复制失败', true)));
        entry.mediaPaths.appendChild(button);
      });
      entry.body.insertAdjacentElement("afterend", entry.mediaPaths);
    }
    if (stick) scrollDown();
  }

  function makeMediaBubble(kind, filename, caption, downloadUrl, messageId, side, timestamp, error, descriptor) {
    var entry = makeBubble(side || "ai", caption || "", messageId, null, null, null, timestamp);
    entry.bubble.classList.add("media-bubble");
    entry.body.classList.add('file-delivery-note');
    setInlineMedia(entry, [{...descriptor, kind: kind, filename: filename, download_url: downloadUrl, error: error}]);
    return entry;
  }

  return {
    mediaKindFromName,
    openLightbox,
    closeLightbox,
    isLightboxOpen: () => lightbox.classList.contains("open"),
    previewMedia,
    previewFile,
    setInlineMedia,
    makeMediaBubble
  };
}
