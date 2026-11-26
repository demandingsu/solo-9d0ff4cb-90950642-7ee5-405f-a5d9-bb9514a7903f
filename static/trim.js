// Add/remove frame-segment rows inside each prop block of the trim editor.
// Rows are plain form arrays (seg_<propId>_start|end|state), so the server
// can read them with getlist without any client-side state.
(function () {
  "use strict";

  document.addEventListener("click", function (event) {
    var addButton = event.target.closest(".add-seg");
    if (addButton) {
      var block = addButton.closest(".seg-block");
      var template = block.querySelector(".seg-template");
      var rows = block.querySelector(".seg-rows");
      rows.appendChild(template.content.firstElementChild.cloneNode(true));
      var firstInput = rows.lastElementChild.querySelector("input");
      if (firstInput) {
        firstInput.focus();
      }
      return;
    }

    var removeButton = event.target.closest(".remove-seg");
    if (removeButton) {
      var row = removeButton.closest(".seg-row");
      if (row) {
        row.remove();
      }
    }
  });
})();
