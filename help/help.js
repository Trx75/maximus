/*
  The help is plain HTML and reads completely without this file. What is here is two conveniences
  that would be tedious without a script: marking which page you are on, and narrowing the settings
  reference to the rows that mention what you are looking for.

  Deliberately no dependencies and no storage. The help ships inside the application, it is opened
  from disk, and a page that remembered filters in localStorage would be a page whose state someone
  else opening the same folder cannot reproduce — which is exactly what a reference is for.
*/

(function () {
  "use strict";

  // Mark the page you are reading in the bar, so the bar is a map and not a list of links.
  var here = location.pathname.split("/").pop() || "index.html";
  document.querySelectorAll("nav.sitenav a").forEach(function (link) {
    var target = link.getAttribute("href") || "";
    if (target.split("#")[0] === here) link.setAttribute("aria-current", "page");
  });

  var box = document.getElementById("filter");
  if (!box) return;

  var count = document.getElementById("filter-count");
  var groups = Array.prototype.slice.call(document.querySelectorAll("section[data-group]"));

  function matches(pair, needle) {
    return (pair[0].textContent + " " + pair[1].textContent).toLowerCase().indexOf(needle) !== -1;
  }

  function pairs(section) {
    var terms = Array.prototype.slice.call(section.querySelectorAll("dl.settings > dt"));
    return terms
      .map(function (dt) {
        var dd = dt.nextElementSibling;
        return dd && dd.tagName === "DD" ? [dt, dd] : null;
      })
      .filter(Boolean);
  }

  function apply() {
    var needle = box.value.trim().toLowerCase();
    var shown = 0;

    groups.forEach(function (section) {
      var seen = 0;
      pairs(section).forEach(function (pair) {
        var hit = needle === "" || matches(pair, needle);
        pair[0].classList.toggle("hidden", !hit);
        pair[1].classList.toggle("hidden", !hit);
        if (hit) seen += 1;
      });
      // A heading for a group with nothing under it is noise while searching, and the group's own
      // sentence is searched too, so a match on the words "the microphone" keeps the voice section.
      var heading = needle !== "" && section.textContent.toLowerCase().indexOf(needle) !== -1;
      section.classList.toggle("hidden", needle !== "" && seen === 0 && !heading);
      shown += seen;
    });

    if (count) {
      count.textContent =
        needle === "" ? "" : shown + (shown === 1 ? " setting matches" : " settings match");
    }
  }

  box.addEventListener("input", apply);

  // "/" jumps to the box, because this page is long and searching it is the usual first move.
  document.addEventListener("keydown", function (event) {
    if (event.key === "/" && document.activeElement !== box) {
      event.preventDefault();
      box.focus();
      box.select();
    }
  });
})();
