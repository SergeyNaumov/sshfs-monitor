document.addEventListener("DOMContentLoaded", () => {
    const tableBody = document.querySelector("#connections-table tbody");
    const searchInput = document.getElementById("search-input");

    let allConnections = [];

    async function updateTable() {
        try {
            const response = await fetch("/connections");
            const connections = await response.json();
            allConnections = Object.entries(connections);
            applyFilter();
        } catch (error) {
            console.error("Ошибка при загрузке данных:", error);
        }
    }

    function stateCell(info) {
        const cell = document.createElement("td");
        if (!info.mounted) {
            cell.textContent = "Не смонтировано";
            cell.style.color = info.desired ? "red" : "gray";
        } else if (info.healthy) {
            cell.textContent = "Смонтировано, здорово";
            cell.style.color = "green";
        } else {
            cell.textContent = "Смонтировано, но не отвечает";
            cell.style.color = "orange";
        }
        return cell;
    }

    function detailsCell(info) {
        const cell = document.createElement("td");
        const parts = [];
        if (info.attempts > 0) parts.push(`попыток: ${info.attempts}`);
        if (info.last_error) parts.push(info.last_error);
        cell.textContent = parts.join("; ");
        cell.style.color = "#666";
        cell.style.fontSize = "0.85em";
        cell.title = info.last_error || "";
        return cell;
    }

    function renderTable(data) {
        tableBody.innerHTML = "";

        data.forEach(([name, info]) => {
            const row = document.createElement("tr");

            const nameCell = document.createElement("td");
            nameCell.textContent = name;
            row.appendChild(nameCell);

            const mountPointCell = document.createElement("td");
            mountPointCell.innerHTML = `<a href="file://${info.mount_point}">${info.mount_point}</a>`;
            row.appendChild(mountPointCell);

            row.appendChild(stateCell(info));
            row.appendChild(detailsCell(info));

            const actionsCell = document.createElement("td");

            const mountButton = document.createElement("button");
            mountButton.textContent = "Монтировать";
            mountButton.disabled = info.mounted;
            mountButton.onclick = () => mountConnection(name);

            const remountButton = document.createElement("button");
            remountButton.textContent = "Перемонтировать";
            remountButton.disabled = !info.mounted && !info.desired;
            remountButton.onclick = () => remountConnection(name);

            const umountButton = document.createElement("button");
            umountButton.textContent = "Размонтировать";
            umountButton.disabled = !info.mounted;
            umountButton.onclick = () => unmountConnection(name);

            actionsCell.appendChild(mountButton);
            actionsCell.appendChild(remountButton);
            actionsCell.appendChild(umountButton);
            row.appendChild(actionsCell);

            tableBody.appendChild(row);
        });
    }

    function applyFilter() {
        const query = searchInput.value.toLowerCase();
        if (!query) {
            renderTable(allConnections);
            return;
        }
        const filtered = allConnections.filter(([name]) => name.toLowerCase().includes(query));
        renderTable(filtered);
    }

    async function post(url) {
        try {
            const res = await fetch(url, { method: "POST" });
            if (!res.ok) {
                const body = await res.json().catch(() => ({}));
                throw new Error(body.detail || `HTTP ${res.status}`);
            }
        } catch (error) {
            console.error("Ошибка запроса:", url, error);
            alert(`${url}: ${error.message}`);
        } finally {
            updateTable();
        }
    }

    const mountConnection = (name) => post(`/connections/${name}/mount`);
    const remountConnection = (name) => post(`/connections/${name}/remount`);
    const unmountConnection = (name) => post(`/connections/${name}/umount`);

    searchInput.oninput = applyFilter;

    updateTable();
    setInterval(updateTable, 5000);
});
