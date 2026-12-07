{
    const subscribeButton = document.querySelector("#digest-subscribe");
    const unsubscribeButton = document.querySelector("#digest-unsubscribe");
    const notice = document.querySelector("#digest-notice");

    async function changeSubscription(button, method, body) {
        button.disabled = true;
        try {
            const response = await fetch("/api/v1/subscription", {
                method,
                headers: body ? {"Content-Type": "application/json"} : {},
                body,
            });
            if (!response.ok) throw new Error();
            window.location.assign("/digest");
        } catch {
            notice.textContent = "Не удалось обновить подписку. Повторите попытку.";
            button.disabled = false;
        }
    }

    subscribeButton?.addEventListener("click", () => {
        const criteria = document.querySelector("#digest-criteria").textContent;
        changeSubscription(subscribeButton, "POST", criteria);
    });
    unsubscribeButton?.addEventListener("click", () => changeSubscription(unsubscribeButton, "DELETE"));
}
