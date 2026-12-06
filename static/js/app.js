/* Сфера — интерфейсные сценарии без внешних зависимостей. */
(function () {
  "use strict";

  var money = new Intl.NumberFormat("ru-RU", {
    minimumFractionDigits: 0,
    maximumFractionDigits: 2
  });

  function ready(callback) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", callback);
    } else {
      callback();
    }
  }

  function byId(id) {
    return document.getElementById(id);
  }

  function parseAmount(value) {
    if (value === null || value === undefined) {
      return 0;
    }
    var normalized = String(value).replace(/\s/g, "").replace(",", ".");
    var number = Number(normalized);
    return Number.isFinite(number) ? number : 0;
  }

  function decimalInput(value) {
    if (value === null || value === undefined || value === "") {
      return "";
    }
    return parseAmount(value).toFixed(2);
  }

  function formatMoney(value) {
    var number = parseAmount(value);
    return money.format(number) + " ₽";
  }

  function csrfToken() {
    var input = document.querySelector("input[name='csrfmiddlewaretoken']");
    if (input) {
      return input.value;
    }
    var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function showFlash(message, variant) {
    var area = byId("flash-area");
    if (!area) {
      window.alert(message);
      return;
    }
    var alert = document.createElement("div");
    alert.className = "alert alert-" + (variant || "success") + " alert-dismissible fade show";
    alert.setAttribute("role", "status");
    alert.textContent = message;

    var close = document.createElement("button");
    close.type = "button";
    close.className = "btn-close";
    close.setAttribute("aria-label", "Закрыть");
    close.addEventListener("click", function () {
      alert.remove();
    });
    alert.appendChild(close);

    area.appendChild(alert);
    window.setTimeout(function () {
      if (alert.isConnected) {
        alert.remove();
      }
    }, 6000);
  }

  function reloadWithFlash(message, variant) {
    try {
      window.sessionStorage.setItem(
        "mb:flash",
        JSON.stringify({ message: message, variant: variant || "success" })
      );
    } catch (error) {
      /* sessionStorage может быть недоступен */
    }
    window.location.reload();
  }

  function restoreFlash() {
    var raw = null;
    try {
      raw = window.sessionStorage.getItem("mb:flash");
      if (raw) {
        window.sessionStorage.removeItem("mb:flash");
      }
    } catch (error) {
      raw = null;
    }
    if (!raw) {
      return;
    }
    try {
      var data = JSON.parse(raw);
      showFlash(data.message, data.variant);
    } catch (error) {
      /* некорректные данные — молча игнорируем */
    }
  }

  function clearErrors(form) {
    form.querySelectorAll("[data-field-error], [data-form-error]").forEach(function (node) {
      node.textContent = "";
    });
    form.querySelectorAll(".is-invalid").forEach(function (node) {
      node.classList.remove("is-invalid");
    });
  }

  function setFormError(form, message) {
    var node = form.querySelector("[data-form-error]");
    if (node) {
      node.textContent = message;
      return;
    }
    showFlash(message, "danger");
  }

  function applyErrors(form, payload) {
    var errors = (payload && payload.errors) || {};
    var shown = false;

    Object.keys(errors).forEach(function (field) {
      var node = form.querySelector('[data-field-error="' + field + '"]');
      if (node) {
        node.textContent = errors[field];
        shown = true;
      }
      form.querySelectorAll('[name="' + field + '"]').forEach(function (input) {
        input.classList.add("is-invalid");
      });
    });

    if (!shown) {
      setFormError(form, (payload && payload.error) || "Не удалось выполнить операцию.");
    }
  }

  function setBusy(form, busy) {
    var submit = form.querySelector("button[type='submit']");
    if (busy) {
      form.dataset.busy = "1";
      if (submit) {
        submit.dataset.originalText = submit.textContent;
        submit.textContent = "Сохраняем…";
        submit.disabled = true;
      }
    } else {
      delete form.dataset.busy;
      if (submit) {
        if (submit.dataset.originalText) {
          submit.textContent = submit.dataset.originalText;
          delete submit.dataset.originalText;
        }
        submit.disabled = false;
      }
    }
  }

  async function postForm(url, form) {
    if (!url || url === "#") {
      throw new Error("Не удалось определить адрес операции. Обновите страницу.");
    }
    var response = await fetch(url, {
      method: "POST",
      headers: {
        "X-Requested-With": "XMLHttpRequest",
        "X-CSRFToken": csrfToken(),
        Accept: "application/json"
      },
      body: new FormData(form),
      credentials: "same-origin"
    });

    var payload = null;
    try {
      payload = await response.json();
    } catch (error) {
      payload = null;
    }

    if (!payload) {
      throw new Error(
        "Сервер вернул неожиданный ответ. Обновите страницу (Ctrl+F5) и попробуйте снова."
      );
    }
    if (!response.ok || payload.ok === false) {
      var failure = new Error(payload.error || "Не удалось выполнить операцию.");
      failure.payload = payload;
      throw failure;
    }
    return payload;
  }

  function hideModal(element) {
    if (element && window.bootstrap && window.bootstrap.Modal) {
      window.bootstrap.Modal.getOrCreateInstance(element).hide();
    }
  }

  /* ---------------------------------------------------------------------- */
  /* Модальные окна                                                          */
  /* ---------------------------------------------------------------------- */

  function fillOrderModal(button) {
    var form = byId("order-edit-form");
    if (!form) {
      return;
    }
    form.action = button.getAttribute("data-edit-url") || "";
    clearErrors(form);

    var values = {
      id_client: button.getAttribute("data-client-id"),
      id_service: button.getAttribute("data-service-id"),
      id_executor: button.getAttribute("data-executor-id"),
      id_scheduled_at: button.getAttribute("data-scheduled"),
      id_total_amount: button.getAttribute("data-total"),
      id_work_details: button.getAttribute("data-details")
    };

    Object.keys(values).forEach(function (id) {
      var input = byId(id);
      if (!input) {
        return;
      }
      input.value = values[id] || "";
    });

    var lead = byId("order-modal-lead");
    if (lead) {
      lead.textContent =
        "Запись #" + (button.getAttribute("data-order-id") || "") +
        " · " + (button.getAttribute("data-client-name") || "клиент");
    }
  }

  function currentPaymentMethod() {
    var form = byId("pay-form");
    var checked = form
      ? form.querySelector('input[name="payment_method"]:checked')
      : null;
    return checked ? checked.value : "cash";
  }

  function payTotalAmount() {
    var form = byId("pay-form");
    return parseAmount((form && form.dataset.totalAmount) || 0);
  }

  function syncMixedPaymentFields() {
    var form = byId("pay-form");
    var mixedFields = byId("mixed-payment-fields");
    var cashInput = byId("id_cash_amount");
    var cardInput = byId("id_card_amount");
    if (!form || !mixedFields) {
      return;
    }
    var isMixed = currentPaymentMethod() === "mixed";
    mixedFields.classList.toggle("is-visible", isMixed);
    mixedFields.setAttribute("aria-hidden", isMixed ? "false" : "true");

    if (isMixed) {
      if (
        cashInput &&
        cardInput &&
        !cashInput.value &&
        !cardInput.value
      ) {
        cashInput.value = payTotalAmount().toFixed(2);
        cardInput.value = "0.00";
      }
    } else {
      if (cashInput) {
        cashInput.value = "";
      }
      if (cardInput) {
        cardInput.value = "";
      }
    }
  }

  function recalcMixedPayment(source) {
    if (currentPaymentMethod() !== "mixed") {
      return;
    }
    var cashInput = byId("id_cash_amount");
    var cardInput = byId("id_card_amount");
    if (!cashInput || !cardInput) {
      return;
    }
    var total = payTotalAmount();
    var value = parseAmount(
      source === "cash" ? cashInput.value : cardInput.value
    );
    if (value < 0) {
      value = 0;
    }
    if (source === "cash") {
      cardInput.value = Math.max(total - value, 0).toFixed(2);
    } else {
      cashInput.value = Math.max(total - value, 0).toFixed(2);
    }
  }

  function fillPayModal(button) {
    var form = byId("pay-form");
    if (!form) {
      return;
    }
    form.action = button.getAttribute("data-pay-url") || "";
    clearErrors(form);

    var amount = parseAmount(
      button.getAttribute("data-amount") ||
        button.getAttribute("data-total") ||
        0
    );
    form.dataset.totalAmount = amount.toFixed(2);

    var label = byId("pay-order-label");
    if (label) {
      label.textContent = button.getAttribute("data-order-label") || "";
    }
    var amountNode = byId("pay-amount-value");
    if (amountNode) {
      amountNode.textContent = formatMoney(amount);
    }

    var method = button.getAttribute("data-payment") || "cash";
    if (["cash", "card", "mixed", "transfer"].indexOf(method) === -1) {
      method = "cash";
    }
    var cashInput = byId("id_cash_amount");
    var cardInput = byId("id_card_amount");
    if (cashInput) {
      cashInput.value = "";
    }
    if (cardInput) {
      cardInput.value = "";
    }
    if (method === "mixed") {
      var cash = parseAmount(button.getAttribute("data-cash-amount"));
      var card = parseAmount(button.getAttribute("data-card-amount"));
      if (cash === 0 && card === 0 && amount > 0) {
        cash = amount;
        card = 0;
      }
      if (cashInput) {
        cashInput.value = cash.toFixed(2);
      }
      if (cardInput) {
        cardInput.value = card.toFixed(2);
      }
    }

    form
      .querySelectorAll('input[name="payment_method"]')
      .forEach(function (radio) {
        radio.checked = radio.value === method;
      });
    syncMixedPaymentFields();
  }

  function fillReviewModal(button) {
    var modal = byId("reviewModal");
    if (!modal) {
      return;
    }
    var message = button.getAttribute("data-review-message") || "";
    var clientName = button.getAttribute("data-review-name") || "";
    var phone = (button.getAttribute("data-review-phone") || "").replace(/\D/g, "");

    var nameNode = byId("review-client-name");
    if (nameNode) {
      nameNode.textContent = clientName;
    }
    var textarea = byId("review-message");
    if (textarea) {
      textarea.value = message;
    }
    var copyButton = byId("review-copy");
    if (copyButton) {
      copyButton.setAttribute("data-copy-text", message);
    }
    var whatsapp = byId("review-whatsapp");
    if (whatsapp) {
      if (phone) {
        whatsapp.href =
          "https://wa.me/" + phone + "?text=" + encodeURIComponent(message);
        whatsapp.hidden = false;
      } else {
        whatsapp.hidden = true;
      }
    }
  }

  function resetServiceModal() {
    var form = byId("service-form");
    if (!form) {
      return;
    }
    form.reset();
    form.action = form.getAttribute("data-action") || form.action;
    var idInput = byId("service-id");
    if (idInput) {
      idInput.value = "";
    }
    var active = byId("id_is_active");
    if (active) {
      active.checked = true;
    }
    var express = byId("id_is_express");
    if (express) {
      express.checked = false;
    }
    ["id_pause_start_min", "id_pause_duration_min"].forEach(function (id) {
      var input = byId(id);
      if (input) {
        input.value = "";
      }
    });
    var title = byId("service-modal-title");
    if (title) {
      title.textContent = "Новая услуга";
    }
    var submit = byId("service-submit");
    if (submit) {
      submit.textContent = "Добавить услугу";
    }
    clearErrors(form);
  }

  function fillServiceModal(button) {
    var form = byId("service-form");
    if (!form) {
      return;
    }
    clearErrors(form);
    var idInput = byId("service-id");
    if (idInput) {
      idInput.value = button.getAttribute("data-service-id") || "";
    }
    byId("id_name").value = button.getAttribute("data-service-name") || "";
    byId("id_price").value = decimalInput(
      button.getAttribute("data-service-price")
    );
    var oldPrice = byId("id_old_price");
    if (oldPrice) {
      oldPrice.value = decimalInput(
        button.getAttribute("data-service-old-price")
      );
    }
    byId("id_cost_price").value = decimalInput(
      button.getAttribute("data-service-cost")
    );
    byId("id_duration_minutes").value = button.getAttribute("data-service-duration") || "60";
    var express = byId("id_is_express");
    if (express) {
      express.checked = button.getAttribute("data-service-express") === "1";
    }
    var pauseStart = byId("id_pause_start_min");
    if (pauseStart) {
      pauseStart.value = button.getAttribute("data-service-pause-start") || "";
    }
    var pauseDuration = byId("id_pause_duration_min");
    if (pauseDuration) {
      pauseDuration.value = button.getAttribute("data-service-pause-duration") || "";
    }
    var active = byId("id_is_active");
    if (active) {
      active.checked = button.getAttribute("data-service-active") === "1";
    }
    var title = byId("service-modal-title");
    if (title) {
      title.textContent = "Изменить услугу";
    }
    var submit = byId("service-submit");
    if (submit) {
      submit.textContent = "Сохранить";
    }
  }

  function fillDeleteModal(button) {
    var form = byId("service-delete-form");
    if (!form) {
      return;
    }
    clearErrors(form);
    form.action = button.getAttribute("data-delete-url") || "";
    var name = byId("service-delete-name");
    if (name) {
      name.textContent = button.getAttribute("data-service-name") || "";
    }
  }

  function resetPromoModal() {
    var form = byId("promo-form");
    if (!form) {
      return;
    }
    form.reset();
    form.action = form.getAttribute("data-action") || form.action;
    var idInput = byId("promo-id");
    if (idInput) {
      idInput.value = "";
    }
    var active = byId("id_is_active");
    if (active) {
      active.checked = true;
    }
    var featured = byId("id_is_featured");
    if (featured) {
      featured.checked = false;
    }
    var title = byId("promo-modal-title");
    if (title) {
      title.textContent = "Новая акция";
    }
    var submit = byId("promo-submit");
    if (submit) {
      submit.textContent = "Создать акцию";
    }
    clearErrors(form);
  }

  function fillPromoModal(button) {
    var form = byId("promo-form");
    if (!form) {
      return;
    }
    clearErrors(form);
    var idInput = byId("promo-id");
    if (idInput) {
      idInput.value = button.getAttribute("data-promo-id") || "";
    }
    var values = {
      id_title: button.getAttribute("data-promo-title"),
      id_description: button.getAttribute("data-promo-description"),
      id_badge_text: button.getAttribute("data-promo-badge"),
      id_promo_code: button.getAttribute("data-promo-code"),
      id_target_url: button.getAttribute("data-promo-url"),
      id_expires_at: button.getAttribute("data-promo-expires")
    };
    Object.keys(values).forEach(function (id) {
      var input = byId(id);
      if (input) {
        input.value = values[id] || "";
      }
    });
    var featured = byId("id_is_featured");
    if (featured) {
      featured.checked = button.getAttribute("data-promo-featured") === "1";
    }
    var active = byId("id_is_active");
    if (active) {
      active.checked = button.getAttribute("data-promo-active") === "1";
    }
    var title = byId("promo-modal-title");
    if (title) {
      title.textContent = "Изменить акцию";
    }
    var submit = byId("promo-submit");
    if (submit) {
      submit.textContent = "Сохранить";
    }
  }

  function fillPromoDeleteModal(button) {
    var form = byId("promo-delete-form");
    if (!form) {
      return;
    }
    clearErrors(form);
    form.action = button.getAttribute("data-delete-url") || "";
    var name = byId("promo-delete-name");
    if (name) {
      name.textContent = button.getAttribute("data-promo-title") || "";
    }
  }

  function setupBookingScheduler() {
    var form = byId("booking-form");
    if (!form) {
      return;
    }
    var serviceSelect = byId("id_service");
    var scheduledInput = form.querySelector("input[name='scheduled_at']");
    if (!serviceSelect || !scheduledInput) {
      return;
    }
    var apiBase = form.getAttribute("data-api-base") || "";
    if (!apiBase) {
      return;
    }

    var calendarStep = form.querySelector('[data-booking-step="calendar"]');
    var slotsStep = form.querySelector('[data-booking-step="slots"]');
    var contactsStep = form.querySelector('[data-booking-step="contacts"]');
    var monthLabel = form.querySelector("[data-calendar-month]");
    var grid = form.querySelector("[data-calendar-grid]");
    var calendarHint = form.querySelector("[data-calendar-hint]");
    var slotsBox = form.querySelector("[data-booking-slots]");
    var slotsHint = form.querySelector("[data-slots-hint]");
    var selectedBox = form.querySelector("[data-selected-slot]");
    var selectedText = form.querySelector("[data-selected-slot-text]");
    var prevButton = form.querySelector("[data-calendar-prev]");
    var nextButton = form.querySelector("[data-calendar-next]");
    var nameInput = byId("id_name");

    var serverToday = form.getAttribute("data-today") || "";
    var todayDate = serverToday
      ? new Date(serverToday + "T00:00:00")
      : new Date();
    var currentMonth = new Date(
      todayDate.getFullYear(),
      todayDate.getMonth(),
      1
    );
    var maxMonth = new Date(
      todayDate.getFullYear(),
      todayDate.getMonth() + 6,
      1
    );
    var selectedDate = "";
    var selectedTime = "";
    var dayData = {};
    var requestSeq = 0;

    function pad(value) {
      return String(value).padStart(2, "0");
    }

    function monthKey(dateObj) {
      return dateObj.getFullYear() + "-" + pad(dateObj.getMonth() + 1);
    }

    function isoDate(dateObj) {
      return (
        dateObj.getFullYear() +
        "-" +
        pad(dateObj.getMonth() + 1) +
        "-" +
        pad(dateObj.getDate())
      );
    }

    function formatMonth(dateObj) {
      var text = new Intl.DateTimeFormat("ru-RU", {
        month: "long",
        year: "numeric"
      }).format(dateObj);
      return text.charAt(0).toUpperCase() + text.slice(1);
    }

    function formatSelectedDate(iso) {
      var parts = iso.split("-");
      return parts[2] + "." + parts[1] + "." + parts[0];
    }

    function setText(node, text) {
      if (node) {
        node.textContent = text;
      }
    }

    function setHint(node, text) {
      if (!node) {
        return;
      }
      node.textContent = text || "";
      node.hidden = !text;
    }

    function setStep(node, visible) {
      if (node) {
        node.hidden = !visible;
      }
    }

    function apiUrl(kind) {
      var base = apiBase.replace(/\/$/, "");
      return base + "/" + encodeURIComponent(serviceSelect.value) + "/" + kind + "/";
    }

    function fetchJson(url) {
      return fetch(url, {
        headers: { Accept: "application/json" },
        credentials: "same-origin"
      }).then(function (response) {
        return response
          .json()
          .catch(function () {
            return null;
          })
          .then(function (payload) {
            if (!response.ok || !payload || payload.ok === false) {
              throw new Error(
                (payload && payload.error) ||
                  "Не удалось загрузить расписание."
              );
            }
            return payload;
          });
      });
    }

    function resetSlotSelection() {
      selectedTime = "";
      scheduledInput.value = "";
      if (slotsBox) {
        slotsBox.innerHTML = "";
      }
      if (selectedBox) {
        selectedBox.hidden = true;
      }
      form.querySelectorAll(".booking-slot.is-selected").forEach(function (button) {
        button.classList.remove("is-selected");
      });
      setStep(contactsStep, false);
    }

    function resetDateSelection() {
      selectedDate = "";
      resetSlotSelection();
      setStep(slotsStep, false);
      setHint(slotsHint, "");
    }

    function renderCalendar() {
      if (!grid) {
        return;
      }
      setText(monthLabel, formatMonth(currentMonth));
      grid.innerHTML = "";
      var firstDay = new Date(
        currentMonth.getFullYear(),
        currentMonth.getMonth(),
        1
      );
      var offset = (firstDay.getDay() + 6) % 7;
      for (var emptyIndex = 0; emptyIndex < offset; emptyIndex += 1) {
        var empty = document.createElement("span");
        empty.className = "booking-calendar__empty";
        grid.appendChild(empty);
      }

      var daysInMonth = new Date(
        currentMonth.getFullYear(),
        currentMonth.getMonth() + 1,
        0
      ).getDate();
      var availableCount = 0;

      for (var day = 1; day <= daysInMonth; day += 1) {
        var dateObj = new Date(
          currentMonth.getFullYear(),
          currentMonth.getMonth(),
          day
        );
        var iso = isoDate(dateObj);
        var info = dayData[iso] || {
          available: false,
          reason: "Нет данных"
        };
        var button = document.createElement("button");
        button.type = "button";
        button.className = "booking-calendar__day";
        button.textContent = String(day);

        if (iso === serverToday) {
          button.classList.add("is-today");
        }
        if (info.available) {
          availableCount += 1;
          button.classList.add("is-available");
          button.addEventListener(
            "click",
            (function (dateIso) {
              return function () {
                chooseDate(dateIso);
              };
            })(iso)
          );
        } else {
          button.disabled = true;
          button.title = info.reason || "Недоступно";
        }
        if (iso === selectedDate) {
          button.classList.add("is-selected");
        }

        var label = formatSelectedDate(iso);
        if (info.reason) {
          label += ", " + info.reason;
        }
        button.setAttribute("aria-label", label);
        grid.appendChild(button);
      }

      if (prevButton) {
        prevButton.disabled =
          monthKey(currentMonth) <= monthKey(todayDate);
      }
      if (nextButton) {
        nextButton.disabled =
          monthKey(currentMonth) >= monthKey(maxMonth);
      }
      if (!calendarHint) {
        return;
      }
      if (availableCount === 0) {
        setHint(
          calendarHint,
          "В этом месяце нет свободных дат для выбранной услуги."
        );
      } else if (!selectedDate) {
        setHint(calendarHint, "Выберите свободную дату.");
      }
    }

    function loadMonth() {
      if (!serviceSelect.value) {
        return;
      }
      var seq = ++requestSeq;
      setHint(calendarHint, "Загрузка свободных дат…");
      if (grid) {
        grid.innerHTML = "";
      }
      fetchJson(apiUrl("days") + "?month=" + monthKey(currentMonth))
        .then(function (payload) {
          if (seq !== requestSeq) {
            return;
          }
          dayData = {};
          (payload.days || []).forEach(function (item) {
            dayData[item.date] = item;
          });
          renderCalendar();
        })
        .catch(function (error) {
          if (seq !== requestSeq) {
            return;
          }
          dayData = {};
          renderCalendar();
          setHint(calendarHint, error.message);
        });
    }

    function renderSlots(payload) {
      if (slotsBox) {
        slotsBox.innerHTML = "";
      }
      var details =
        payload.slot_details ||
        (payload.slots || []).map(function (time) {
          return { time: time, is_overbook: false };
        });

      if (!details.length) {
        setHint(
          slotsHint,
          payload.message || "На эту дату нет свободного времени."
        );
        return;
      }

      details.forEach(function (item) {
        var button = document.createElement("button");
        button.type = "button";
        button.className =
          "booking-slot" + (item.is_overbook ? " is-overbook" : "");
        button.textContent = item.time;
        if (item.is_overbook) {
          var flag = document.createElement("span");
          flag.className = "booking-slot__flag";
          flag.textContent = "вклинивание";
          button.appendChild(flag);
        }
        button.addEventListener("click", function () {
          chooseSlot(item.time, item.is_overbook, button);
        });
        if (slotsBox) {
          slotsBox.appendChild(button);
        }
      });

      var hint = payload.is_express
        ? "Экспресс-услуга: можно выбрать свободное окно или вклинивание."
        : "Выберите удобное время.";
      if (
        payload.is_express &&
        payload.overbook_remaining !== null &&
        payload.overbook_remaining !== undefined
      ) {
        hint += " Осталось вклиниваний: " + payload.overbook_remaining + ".";
      }
      setHint(slotsHint, hint);
    }

    function chooseDate(iso) {
      selectedDate = iso;
      resetSlotSelection();
      setStep(slotsStep, true);
      setHint(slotsHint, "Загрузка свободного времени…");
      renderCalendar();

      var seq = ++requestSeq;
      fetchJson(apiUrl("slots") + "?date=" + encodeURIComponent(iso))
        .then(function (payload) {
          if (seq !== requestSeq || selectedDate !== iso) {
            return;
          }
          renderSlots(payload);
        })
        .catch(function (error) {
          if (seq !== requestSeq) {
            return;
          }
          setHint(slotsHint, error.message);
        });
    }

    function chooseSlot(time, isOverbook, button) {
      selectedTime = time;
      scheduledInput.value = selectedDate + "T" + time;
      form.querySelectorAll(".booking-slot.is-selected").forEach(function (node) {
        node.classList.remove("is-selected");
      });
      if (button) {
        button.classList.add("is-selected");
      }
      if (selectedBox) {
        selectedBox.hidden = false;
      }
      if (selectedText) {
        selectedText.textContent =
          formatSelectedDate(selectedDate) +
          ", " +
          time +
          (isOverbook ? " · вклинивание" : "");
      }
      setStep(contactsStep, true);
      setHint(slotsHint, "Время выбрано. Осталось указать контакты.");
      if (nameInput) {
        nameInput.focus({ preventScroll: true });
      }
    }

    function onServiceChange() {
      resetDateSelection();
      if (!serviceSelect.value) {
        setStep(calendarStep, false);
        setHint(calendarHint, "Сначала выберите услугу.");
        setText(monthLabel, "—");
        if (grid) {
          grid.innerHTML = "";
        }
        return;
      }
      currentMonth = new Date(
        todayDate.getFullYear(),
        todayDate.getMonth(),
        1
      );
      setStep(calendarStep, true);
      loadMonth();
    }

    if (prevButton) {
      prevButton.addEventListener("click", function () {
        currentMonth = new Date(
          currentMonth.getFullYear(),
          currentMonth.getMonth() - 1,
          1
        );
        resetDateSelection();
        loadMonth();
      });
    }
    if (nextButton) {
      nextButton.addEventListener("click", function () {
        currentMonth = new Date(
          currentMonth.getFullYear(),
          currentMonth.getMonth() + 1,
          1
        );
        resetDateSelection();
        loadMonth();
      });
    }
    serviceSelect.addEventListener("change", onServiceChange);

    form.addEventListener("submit", function (event) {
      if (!serviceSelect.value) {
        event.preventDefault();
        setStep(calendarStep, true);
        setHint(calendarHint, "Сначала выберите услугу.");
        serviceSelect.focus();
        return;
      }
      if (!scheduledInput.value) {
        event.preventDefault();
        setStep(calendarStep, true);
        setHint(calendarHint, "Выберите дату и время записи.");
        if (grid) {
          grid.scrollIntoView({ behavior: "smooth", block: "center" });
        }
      }
    });

    var initialScheduled = (
      form.getAttribute("data-selected-scheduled") || ""
    ).trim();
    var scheduledLooksValid =
      /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(initialScheduled);
    if (scheduledLooksValid) {
      var parts = initialScheduled.replace(" ", "T").split("T");
      selectedDate = parts[0];
      selectedTime = parts[1].slice(0, 5);
      if (selectedBox) {
        selectedBox.hidden = false;
      }
      if (selectedText) {
        selectedText.textContent =
          formatSelectedDate(selectedDate) + ", " + selectedTime;
      }
    } else {
      onServiceChange();
    }
  }

  function setupServicesCarousel() {
    var carousel = byId("servicesCarousel");
    if (!carousel) {
      return;
    }
    var prev = document.querySelector("[data-carousel-prev]");
    var next = document.querySelector("[data-carousel-next]");
    if (!prev && !next) {
      return;
    }

    function cardStep() {
      var card = carousel.querySelector(".sfera-service-card");
      if (!card) {
        return Math.max(carousel.clientWidth * 0.8, 220);
      }
      return card.getBoundingClientRect().width + 16;
    }

    function updateArrows() {
      var maxScroll = carousel.scrollWidth - carousel.clientWidth;
      if (prev) {
        prev.disabled = carousel.scrollLeft <= 2;
      }
      if (next) {
        next.disabled = carousel.scrollLeft >= maxScroll - 2;
      }
    }

    if (prev) {
      prev.addEventListener("click", function () {
        carousel.scrollBy({ left: -cardStep(), behavior: "smooth" });
      });
    }
    if (next) {
      next.addEventListener("click", function () {
        carousel.scrollBy({ left: cardStep(), behavior: "smooth" });
      });
    }

    carousel.addEventListener("scroll", updateArrows, { passive: true });
    window.addEventListener("resize", updateArrows);
    updateArrows();
  }

  function setupPublicPhotoLightbox() {
    var modalEl = byId("publicPhotoModal");
    if (!modalEl) {
      return;
    }
    var imageEl = byId("public-photo-image");
    var captionEl = byId("public-photo-caption");
    var serviceEl = byId("public-photo-service");
    var counterEl = byId("public-photo-counter");
    var prevEl = byId("public-photo-prev");
    var nextEl = byId("public-photo-next");
    var bookEl = byId("public-photo-book");
    if (!imageEl || !prevEl || !nextEl) {
      return;
    }

    var items = [];
    var index = 0;

    function renderPhoto() {
      if (!items.length) {
        return;
      }
      var item = items[index];
      imageEl.src = item.url;
      imageEl.alt = item.caption || item.service || "Фото услуги";
      if (captionEl) {
        captionEl.textContent = item.caption || "";
        captionEl.hidden = !item.caption;
      }
      if (serviceEl) {
        serviceEl.textContent = item.service || "";
      }
      if (counterEl) {
        counterEl.textContent = index + 1 + " из " + items.length;
      }
      prevEl.disabled = index === 0;
      nextEl.disabled = index === items.length - 1;
      if (bookEl) {
        bookEl.href = item.serviceId
          ? "?service=" + encodeURIComponent(item.serviceId) + "#booking"
          : "#booking";
      }
    }

    function openPhoto(button) {
      var group = button.getAttribute("data-photo-group") || "";
      var triggers = Array.prototype.filter.call(
        document.querySelectorAll(".js-public-photo"),
        function (node) {
          return node.getAttribute("data-photo-group") === group;
        }
      );
      if (!triggers.length) {
        return;
      }
      items = triggers.map(function (node) {
        return {
          url: node.getAttribute("data-photo-url") || "",
          caption: node.getAttribute("data-photo-caption") || "",
          service: node.getAttribute("data-photo-service") || "",
          serviceId: node.getAttribute("data-photo-service-id") || ""
        };
      });
      index = Math.max(triggers.indexOf(button), 0);
      renderPhoto();
      if (window.bootstrap && window.bootstrap.Modal) {
        window.bootstrap.Modal.getOrCreateInstance(modalEl).show();
      }
    }

    document.querySelectorAll(".js-public-photo").forEach(function (button) {
      button.addEventListener("click", function (event) {
        event.preventDefault();
        openPhoto(button);
      });
    });

    prevEl.addEventListener("click", function () {
      if (index > 0) {
        index -= 1;
        renderPhoto();
      }
    });
    nextEl.addEventListener("click", function () {
      if (index < items.length - 1) {
        index += 1;
        renderPhoto();
      }
    });
    modalEl.addEventListener("keydown", function (event) {
      if (event.key === "ArrowLeft" && index > 0) {
        index -= 1;
        renderPhoto();
      } else if (event.key === "ArrowRight" && index < items.length - 1) {
        index += 1;
        renderPhoto();
      }
    });
  }

  /* ---------------------------------------------------------------------- */
  /* AJAX-формы                                                              */
  /* ---------------------------------------------------------------------- */

  function submitAjax(form) {
    if (form.dataset.busy === "1") {
      return;
    }
    clearErrors(form);
    setBusy(form, true);
    postForm(form.action, form)
      .then(function (payload) {
        reloadWithFlash(payload.message || "Готово.");
      })
      .catch(function (error) {
        applyErrors(form, error.payload || {});
        setBusy(form, false);
      });
  }

  /* ---------------------------------------------------------------------- */
  /* Копирование                                                            */
  /* ---------------------------------------------------------------------- */

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.left = "-9999px";
      document.body.appendChild(area);
      area.select();
      try {
        document.execCommand("copy");
        resolve();
      } catch (error) {
        reject(error);
      } finally {
        area.remove();
      }
    });
  }

  /* ---------------------------------------------------------------------- */
  /* Инициализация                                                          */
  /* ---------------------------------------------------------------------- */

  ready(function () {
    restoreFlash();

    if (!window.fetch) {
      showFlash("Браузер не поддерживает fetch — обновите браузер.", "danger");
      return;
    }
    if (!window.bootstrap) {
      showFlash(
        "Bootstrap не загрузился: модальные окна недоступны. Обновите страницу через Ctrl+F5.",
        "danger"
      );
    }

    // Модалка записи.
    var orderModal = byId("orderModal");
    if (orderModal) {
      orderModal.addEventListener("show.bs.modal", function (event) {
        if (event.relatedTarget) {
          fillOrderModal(event.relatedTarget);
        }
      });
      orderModal.addEventListener("shown.bs.modal", function () {
        var first = byId("id_client");
        if (first) {
          first.focus();
        }
      });
    }

    // Модалка оплаты.
    var payModal = byId("payModal");
    if (payModal) {
      payModal.addEventListener("show.bs.modal", function (event) {
        if (event.relatedTarget) {
          fillPayModal(event.relatedTarget);
        }
      });
      payModal.addEventListener("shown.bs.modal", function () {
        var method = payModal.querySelector('input[name="payment_method"]');
        if (method) {
          method.focus();
        }
      });

      var payForm = byId("pay-form");
      if (payForm) {
        payForm
          .querySelectorAll('input[name="payment_method"]')
          .forEach(function (radio) {
            radio.addEventListener("change", syncMixedPaymentFields);
          });
        var cashInput = byId("id_cash_amount");
        if (cashInput) {
          cashInput.addEventListener("input", function () {
            recalcMixedPayment("cash");
          });
        }
        var cardInput = byId("id_card_amount");
        if (cardInput) {
          cardInput.addEventListener("input", function () {
            recalcMixedPayment("card");
          });
        }
      }
    }

    // Модалка услуги.
    var serviceModal = byId("serviceModal");
    if (serviceModal) {
      serviceModal.addEventListener("show.bs.modal", function (event) {
        var button = event.relatedTarget;
        if (button && button.getAttribute("data-service-id")) {
          fillServiceModal(button);
        } else {
          resetServiceModal();
        }
      });
    }

    // Удаление услуги.
    var deleteModal = byId("serviceDeleteModal");
    if (deleteModal) {
      deleteModal.addEventListener("show.bs.modal", function (event) {
        if (event.relatedTarget) {
          fillDeleteModal(event.relatedTarget);
        }
      });
    }

    // Модалка фотографий услуги: открывается по ?photos=<id>.
    var photosModalEl = byId("servicePhotosModal");
    if (photosModalEl) {
      if (photosModalEl.getAttribute("data-open") === "1" && window.bootstrap) {
        window.bootstrap.Modal.getOrCreateInstance(photosModalEl).show();
      }
      photosModalEl.addEventListener("hidden.bs.modal", function () {
        try {
          var url = new URL(window.location.href);
          if (url.searchParams.has("photos")) {
            url.searchParams.delete("photos");
            url.hash = "";
            window.history.replaceState(null, "", url);
          }
        } catch (error) {
          /* без URL API просто оставляем адрес как есть */
        }
      });
    }

    // Первый клик по «Удалить» у фото просит подтверждение, второй — удаляет.
    document.addEventListener("click", function (event) {
      var button = event.target.closest(".js-photo-delete");
      if (!button) {
        return;
      }
      if (button.dataset.confirmed === "1") {
        return;
      }
      event.preventDefault();
      button.dataset.confirmed = "1";
      button.classList.add("is-confirming");
      var label = button.querySelector(".photo-delete-label");
      if (label) {
        label.textContent = "Точно?";
      }
      window.setTimeout(function () {
        if (!button.isConnected) {
          return;
        }
        button.dataset.confirmed = "";
        button.classList.remove("is-confirming");
        if (label) {
          label.textContent = "Удалить";
        }
      }, 3000);
    });

    // Акции и партнёрские предложения.
    var promoModal = byId("promoModal");
    if (promoModal) {
      promoModal.addEventListener("show.bs.modal", function (event) {
        var button = event.relatedTarget;
        if (button && button.getAttribute("data-promo-id")) {
          fillPromoModal(button);
        } else {
          resetPromoModal();
        }
      });
    }

    var promoDeleteModal = byId("promoDeleteModal");
    if (promoDeleteModal) {
      promoDeleteModal.addEventListener("show.bs.modal", function (event) {
        if (event.relatedTarget) {
          fillPromoDeleteModal(event.relatedTarget);
        }
      });
    }

    // Модалка запроса отзыва.
    var reviewModal = byId("reviewModal");
    if (reviewModal) {
      reviewModal.addEventListener("show.bs.modal", function (event) {
        if (event.relatedTarget) {
          fillReviewModal(event.relatedTarget);
        }
      });
    }

    // Назначение мастера-исполнителя прямо из карточки.
    document.querySelectorAll(".executor-form select[name='executor']").forEach(function (select) {
      select.addEventListener("change", function () {
        var form = select.closest("form");
        if (!form) {
          return;
        }
        if (typeof form.requestSubmit === "function") {
          form.requestSubmit();
        } else {
          form.submit();
        }
      });
    });

    // Универсальные AJAX-формы.
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || form.tagName !== "FORM") {
        return;
      }
      if (form.getAttribute("data-ajax-form")) {
        event.preventDefault();
        submitAjax(form);
      }
    });

    // Быстрый перевод по этапам.
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || !form.classList || !form.classList.contains("js-advance")) {
        return;
      }
      event.preventDefault();
      var button = form.querySelector("button[type='submit']");
      if (button) {
        button.disabled = true;
      }
      postForm(form.action, form)
        .then(function (payload) {
          reloadWithFlash(payload.message || "Этап обновлён.");
        })
        .catch(function (error) {
          if (button) {
            button.disabled = false;
          }
          showFlash(error.message, "danger");
        });
    });

    // Мобильный сайдбар кабинета.
    var appSidebar = byId("appSidebar");
    var sidebarBackdrop = document.querySelector(".app-sidebar-backdrop");
    var sidebarToggles = document.querySelectorAll("[data-sidebar-toggle]");
    var sidebarClosers = document.querySelectorAll("[data-sidebar-close]");
    var mobileSidebar = window.matchMedia("(max-width: 991.98px)");

    function setSidebar(open) {
      if (!appSidebar) {
        return;
      }
      appSidebar.classList.toggle("is-open", open);
      if (sidebarBackdrop) {
        sidebarBackdrop.classList.toggle("is-open", open);
      }
      document.body.classList.toggle("sidebar-open", open);
      sidebarToggles.forEach(function (button) {
        button.setAttribute("aria-expanded", open ? "true" : "false");
      });
    }

    sidebarToggles.forEach(function (button) {
      button.addEventListener("click", function () {
        setSidebar(!appSidebar.classList.contains("is-open"));
      });
    });
    sidebarClosers.forEach(function (button) {
      button.addEventListener("click", function () {
        setSidebar(false);
      });
    });
    if (appSidebar) {
      appSidebar.querySelectorAll("a").forEach(function (link) {
        link.addEventListener("click", function () {
          if (mobileSidebar.matches) {
            setSidebar(false);
          }
        });
      });
      appSidebar.querySelectorAll('[data-bs-toggle="modal"]').forEach(function (button) {
        button.addEventListener("click", function () {
          if (mobileSidebar.matches) {
            setSidebar(false);
          }
        });
      });
    }
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && appSidebar && appSidebar.classList.contains("is-open")) {
        setSidebar(false);
      }
    });
    if (mobileSidebar.addEventListener) {
      mobileSidebar.addEventListener("change", function (event) {
        if (!event.matches) {
          setSidebar(false);
        }
      });
    }

    // Переключение «Воронка / Список / Календарь» и масштаба календаря
    // без перезагрузки: все представления уже отрендерены на странице.
    var viewLinks = document.querySelectorAll("[data-view-switch]");
    var scaleLinks = document.querySelectorAll("[data-calendar-scale]");
    var calendarPanes = document.querySelectorAll(".calendar-pane");
    var calendarNavs = document.querySelectorAll("[data-calendar-nav]");
    var kanban = byId("kanban-view");
    var list = byId("list-view");
    var calendarView = byId("calendar-view");
    var dashboardSummary = byId("dashboard-summary");
    var boardToolbar = byId("board-toolbar");
    var calendarControls = byId("calendar-controls");
    var listFilters = byId("list-filters");

    function currentCalendarScale() {
      var active = document.querySelector("[data-calendar-scale].is-active");
      return active ? active.getAttribute("data-calendar-scale") : "month";
    }

    function currentCalendarDate() {
      var input = document.querySelector("[data-calendar-date]");
      return input ? input.value : "";
    }

    function applyCalendarScale(scale) {
      scaleLinks.forEach(function (item) {
        var active = item.getAttribute("data-calendar-scale") === scale;
        item.classList.toggle("is-active", active);
        item.setAttribute("aria-selected", active ? "true" : "false");
      });
      calendarPanes.forEach(function (pane) {
        var own = pane.id.replace("calendar-", "").replace("-view", "");
        pane.hidden = own !== scale;
      });
      calendarNavs.forEach(function (nav) {
        nav.hidden = nav.getAttribute("data-calendar-nav") !== scale;
      });
    }

    function applyDashboardMode(mode, scale, updateUrl) {
      if (!kanban || !list) {
        return;
      }
      var calendar = mode === "calendar";
      var chosenScale = scale || currentCalendarScale();
      kanban.hidden = mode !== "kanban";
      list.hidden = mode !== "list";
      if (calendarView) {
        calendarView.hidden = !calendar;
      }
      if (dashboardSummary) {
        dashboardSummary.hidden = calendar;
      }
      if (boardToolbar) {
        boardToolbar.hidden = calendar;
        boardToolbar.classList.toggle(
          "board-toolbar--empty",
          mode !== "list"
        );
      }
      if (listFilters) {
        listFilters.hidden = mode !== "list";
      }
      if (calendarControls) {
        calendarControls.hidden = !calendar;
      }
      viewLinks.forEach(function (item) {
        var active = item.getAttribute("data-view-switch") === mode;
        item.classList.toggle("is-active", active);
        item.setAttribute("aria-selected", active ? "true" : "false");
      });
      if (calendar) {
        applyCalendarScale(chosenScale);
      }

      var pageTitle = document.querySelector(".app-topbar__title");
      var title = mode === "list"
        ? "Заказы"
        : (calendar ? "Календарь" : "Рабочий стол");
      if (pageTitle) {
        pageTitle.textContent = title;
      }
      document.title = title + " — Сфера";

      var activeSection = mode === "list" ? "orders" : "dashboard";
      document.querySelectorAll("[data-sidebar-section]").forEach(function (item) {
        item.classList.toggle(
          "is-active",
          item.getAttribute("data-sidebar-section") === activeSection
        );
      });

      if (!updateUrl) {
        return;
      }
      try {
        var url = new URL(window.location.href);
        url.searchParams.set("view", mode);
        if (calendar) {
          url.searchParams.set("scale", chosenScale);
          var selected = currentCalendarDate();
          if (selected) {
            url.searchParams.set("date", selected);
          }
        } else {
          url.searchParams.delete("scale");
          url.searchParams.delete("date");
        }
        window.history.replaceState(null, "", url);
      } catch (error) {
        /* старые браузеры — просто без обновления адреса */
      }
    }

    viewLinks.forEach(function (link) {
      link.addEventListener("click", function (event) {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
          return;
        }
        var mode = link.getAttribute("data-view-switch");
        if (!kanban || !list || (mode === "calendar" && !calendarView)) {
          return;
        }
        event.preventDefault();
        var scale = "month";
        if (mode === "calendar") {
          try {
            var linkUrl = new URL(link.href, window.location.origin);
            scale = linkUrl.searchParams.get("scale") || currentCalendarScale();
          } catch (error) {
            scale = currentCalendarScale();
          }
        }
        applyDashboardMode(mode, scale, true);
      });
    });

    scaleLinks.forEach(function (link) {
      link.addEventListener("click", function (event) {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
          return;
        }
        if (!calendarView) {
          return;
        }
        event.preventDefault();
        applyDashboardMode(
          "calendar",
          link.getAttribute("data-calendar-scale") || "month",
          true
        );
      });
    });

    // Автопереход к выбранной дате. Кнопка «Показать» больше не нужна.
    document.querySelectorAll("[data-calendar-date]").forEach(function (input) {
      input.addEventListener("change", function () {
        if (input.form) {
          input.form.submit();
        }
      });
    });

    // Мгновенный поиск по клиентам.
    document.querySelectorAll("[data-instant-search]").forEach(function (input) {
      var table = document.querySelector(input.getAttribute("data-instant-search"));
      if (!table) {
        return;
      }
      var rows = Array.prototype.slice.call(
        table.querySelectorAll(input.getAttribute("data-search-row") || "[data-client-row]")
      );
      if (!rows.length) {
        return;
      }
      var counter = byId("client-search-count");
      var emptyBox = byId("client-search-empty");
      var serverEmpty = table.querySelector(".empty-row");

      var searchForm = input.closest("form");
      if (searchForm) {
        // Список фильтруется на клиенте — не перезагружаем страницу по Enter.
        searchForm.addEventListener("submit", function (event) {
          event.preventDefault();
        });
      }

      input.addEventListener("input", function () {
        var needle = input.value.trim().toLowerCase();

        // Если список пришёл с сервера уже отфильтрованным (?q=…),
        // очистка поля должна вернуть всех клиентов.
        if (!needle) {
          try {
            var current = new URL(window.location.href);
            if (current.searchParams.has("q")) {
              current.searchParams.delete("q");
              window.location.href = current.toString();
              return;
            }
          } catch (error) {
            /* без URL API просто фильтруем доступные строки */
          }
        }

        var visible = 0;

        rows.forEach(function (row) {
          var haystack = (row.getAttribute("data-search") || "").toLowerCase();
          var match = !needle || haystack.indexOf(needle) !== -1;
          row.hidden = !match;
          if (match) {
            visible += 1;
          }
        });

        if (serverEmpty) {
          serverEmpty.hidden = true;
        }
        if (emptyBox) {
          emptyBox.hidden = !(needle && visible === 0);
        }
        if (counter) {
          counter.textContent = needle
            ? "Найдено: " + visible
            : "Найдено: " + rows.length;
        }
      });
    });

    // Копирование промокода акции с откликом прямо на кнопке.
    document.addEventListener("click", function (event) {
      var button = event.target.closest(".js-copy-promo");
      if (!button) {
        return;
      }
      var text = button.getAttribute("data-copy-text") || "";
      if (!text) {
        return;
      }
      var label = button.querySelector("[data-copy-label]");
      if (label && !button.dataset.copyOriginal) {
        button.dataset.copyOriginal = label.textContent;
      }
      copyText(text)
        .then(function () {
          if (label) {
            label.textContent = "Скопировано";
          }
          button.classList.add("is-copied");
          window.setTimeout(function () {
            if (label && button.dataset.copyOriginal) {
              label.textContent = button.dataset.copyOriginal;
            }
            button.classList.remove("is-copied");
          }, 2200);
        })
        .catch(function () {
          if (label) {
            label.textContent = "Не удалось скопировать";
          }
          window.setTimeout(function () {
            if (label && button.dataset.copyOriginal) {
              label.textContent = button.dataset.copyOriginal;
            }
          }, 2600);
        });
    });

    // Копирование текста (напоминания, ссылки).
    document.addEventListener("click", function (event) {
      var button = event.target.closest(".js-copy");
      if (!button) {
        return;
      }
      var text = button.getAttribute("data-copy-text") || "";
      if (!text) {
        return;
      }
      copyText(text)
        .then(function () {
          showFlash("Скопировано в буфер обмена.", "success");
        })
        .catch(function () {
          showFlash("Не удалось скопировать — выделите текст вручную.", "danger");
        });
    });

    // Подстановка цены услуги в сумму новой записи.
    var orderForm = document.querySelector("[data-order-form]");
    if (orderForm) {
      var serviceSelect = orderForm.querySelector(
        orderForm.getAttribute("data-service-select") || "#id_service"
      );
      var totalField = orderForm.querySelector(
        orderForm.getAttribute("data-total-field") || "#id_total_amount"
      );
      if (serviceSelect && totalField) {
        serviceSelect.addEventListener("change", function () {
          var option = serviceSelect.options[serviceSelect.selectedIndex];
          var price = option ? option.getAttribute("data-price") : "";
          if (price !== null && price !== "") {
            totalField.value = parseAmount(price).toFixed(2);
          }
        });
      }
    }

    // Выбор услуги на публичной странице компании.
    var bookingForm = byId("booking-form");
    var bookingService = byId("id_service");
    if (bookingForm && bookingService) {
      var scrollToBooking = function (focusId) {
        var section = byId("booking");
        if (section) {
          section.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        window.setTimeout(function () {
          var field = byId(focusId);
          if (field) {
            field.focus({ preventScroll: true });
          }
        }, 350);
      };

      document.querySelectorAll("[data-book-service]").forEach(function (link) {
        link.addEventListener("click", function (event) {
          event.preventDefault();
          var serviceId = link.getAttribute("data-book-service");
          bookingService.value = serviceId;
          bookingService.dispatchEvent(new Event("change", { bubbles: true }));
          try {
            var url = new URL(window.location.href);
            url.searchParams.set("service", serviceId);
            url.hash = "booking";
            window.history.replaceState(null, "", url);
          } catch (error) {
            /* без URL API форма всё равно уже выбрана */
          }
          scrollToBooking("id_service");
        });
      });

      document.querySelectorAll("[data-book-general]").forEach(function (link) {
        link.addEventListener("click", function (event) {
          event.preventDefault();
          bookingService.value = "";
          bookingService.dispatchEvent(new Event("change", { bubbles: true }));
          try {
            var url = new URL(window.location.href);
            url.searchParams.delete("service");
            url.hash = "booking";
            window.history.replaceState(null, "", url);
          } catch (error) {
            /* игнорируем */
          }
          scrollToBooking("id_service");
        });
      });

      try {
        if (new URL(window.location.href).searchParams.has("service")) {
          scrollToBooking("id_service");
        }
      } catch (error) {
        /* без URL API остаётся обычная якорная навигация */
      }
    }

    // Витрина услуг: горизонтальная карусель и лайтбокс фотографий.
    setupServicesCarousel();
    setupPublicPhotoLightbox();

    // Пошаговая запись: услуга → календарь → слоты → контакты.
    setupBookingScheduler();

    // Имя выбранного файла в зоне загрузки.
    document.querySelectorAll(".upload-drop input[type='file']").forEach(function (input) {
      input.addEventListener("change", function () {
        var drop = input.closest(".upload-drop");
        var title = drop ? drop.querySelector(".upload-drop__title") : null;
        if (title && input.files && input.files.length) {
          title.textContent = input.files[0].name;
        }
      });
    });
  });
})();
